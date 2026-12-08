"""Run or replay S1 without CAD execution, Temporal, or geometry scoring."""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from cadtest.requirements import annotate_report, validate_contract
from benchmark.cad_test_report import write_html_report


async def generate_requirements(objective):
    from app.agent.durable_planner import DurableAgentPlanner

    plan = await DurableAgentPlanner().requirements_generation(objective, source_objective=objective)
    return plan.model_dump(mode="json")


def _write(report, output):
    path = output / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    write_html_report(path)
    return report


async def run_live(contract, output, timeout=120):
    from app.evaluation.mode import configure_process_mode

    previous_mode = os.environ.get("CAD_EVALUATION_MODE")
    configure_process_mode("observe")
    try:
        return await _run_live(contract, output, timeout)
    finally:
        if previous_mode is None:
            os.environ.pop("CAD_EVALUATION_MODE", None)
        else:
            os.environ["CAD_EVALUATION_MODE"] = previous_mode


async def _run_live(contract, output, timeout):
    from app.evaluation.integration import ensure_live_session, record_activity_failure, record_activity_result
    from app.evaluation.store import FileEvaluationStore

    validate_contract(contract)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    output.mkdir(parents=True, exist_ok=True)
    workflow_id = "s1-probe-" + uuid4().hex
    payload = {"workflow_run_id": workflow_id, "objective": contract["objective"], "operation": "generate"}
    run_id = ensure_live_session(payload, root=output, source_kind="requirements_probe", source_id=contract["case_id"])
    if not run_id:
        raise ValueError("cannot create S1 evidence store")
    started = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    error = None
    cancelled = None

    async def execute():
        requirements = await generate_requirements(contract["objective"])
        record_activity_result(payload, "agent_v2.requirements", {"requirements": requirements}, root=output,
                               event_id=workflow_id + ":requirements", started_at=started,
                               finished_at=datetime.now(timezone.utc).isoformat(),
                               duration_ms=round((time.monotonic() - clock) * 1000))

    try:
        await asyncio.wait_for(execute(), timeout=timeout)
    except (Exception, asyncio.CancelledError) as exc:
        error = type(exc).__name__
        record_activity_failure(payload, "agent_v2.requirements", RuntimeError(error), root=output,
                                event_id=workflow_id + ":failure", started_at=started,
                                finished_at=datetime.now(timezone.utc).isoformat(),
                                duration_ms=round((time.monotonic() - clock) * 1000))
        if isinstance(exc, asyncio.CancelledError):
            error = "CancelledError"
            cancelled = exc
    store = FileEvaluationStore(output)
    store.finish(run_id, "error" if error else "finished")
    snapshot = json.loads(store.path_for(run_id).read_text(encoding="utf-8"))
    report = {
        "schema_version": "cadtest-s1-probe-report.v1",
        "manifest": {"run_id": workflow_id, "case_ids": [contract["case_id"]], "repeat": 1, "started_at": started,
                     "execution_scope": "DurableAgentPlanner.requirements_generation", "full_workflow_executed": False,
                     "planner_options": {"require_acceptance": False, "output_formats": ["step", "stl"]}},
        "cases": [{"id": contract["case_id"], "description": contract["objective"],
                   "runs": [{"repeat": 1, "live_evaluation": snapshot, "error": error,
                             "live_report_path": str(store.path_for(run_id))}]}],
    }
    result = _write(annotate_report(report, contract), output)
    if cancelled is not None:
        raise cancelled
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("live", "replay"))
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args(argv)
    try:
        contract = validate_contract(json.loads(args.contract.read_text(encoding="utf-8-sig")))
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if (args.command == "replay") != (args.input is not None):
            raise ValueError("--input is required only for replay")
        source = None
        if args.input is not None:
            source_bytes = args.input.read_bytes()
            source = json.loads(source_bytes)
            if not isinstance(source, dict) or not isinstance(source.get("cases"), list):
                raise ValueError("replay requires a batch/S1 report with cases")
        output = (args.out or Path(__file__).parent / "reports" / "s1" /
                  (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid4().hex[:8])).resolve()
        output.mkdir(parents=True, exist_ok=False)
        if source is not None:
            report = annotate_report(source, contract)
            report["stage_acceptance_metadata"].update(mode="historical_diagnostic_replay",
                                                       source_report_sha256=hashlib.sha256(source_bytes).hexdigest())
            _write(report, output)
        else:
            print("S1: running real requirements planner; timeout=" + str(args.timeout) + "s", flush=True)
            report = asyncio.run(run_live(contract, output, args.timeout))
        print(output / "report.html")
        counts = report["stage_summary"]["S1"]
        print(json.dumps(counts, ensure_ascii=False))
        return 0 if counts["total"] > 0 and counts["passed"] == counts["total"] else 1
    except (ValueError, OSError, TypeError, KeyError) as exc:
        print("S1 input/output error: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
