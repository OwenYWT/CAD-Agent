"""Benchmark adapter for the production durable execution path.

This module deliberately does not create a project, branch, revision, model,
or validation result. A live benchmark must be pointed at an existing workspace
and must consume the report written by the real API/Worker execution path.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from uuid import UUID

from app.evaluation.integration import evaluation_run_id_for_workflow
from app.evaluation.cad_test_evidence import cad_test_observation_complete
from app.evaluation.cad_test_observer import CAD_TEST_TERMINAL_STATUSES
from app.evaluation.store import FileEvaluationStore
from app.models.schemas import GenerateResponse
from app.services.durable_submission import (
    DurableSubmission,
    submit_durable_workflow,
    wait_for_compatibility_response,
)
from app.workflows.temporal import confirm_mcad_workflow
from benchmark import metrics as M
from benchmark.cad_test_gate import cad_test_delivery_passed, live_execution_succeeded


@dataclass(frozen=True)
class LiveBenchmarkContext:
    principal: Any
    project_id: UUID
    branch_id: UUID
    expected_base_revision_id: UUID
    report_root: Path
    timeout_seconds: float = 180.0
    cad_test_timeout_seconds: float | None = None
    run_id: str = "live-benchmark"
    dataset_hash: str | None = None
    worker_build_id: str | None = None


Submitter = Callable[..., Awaitable[DurableSubmission]]
Waiter = Callable[..., Awaitable[GenerateResponse]]
Confirmer = Callable[..., Awaitable[None]]


def _run_id_from_report(report: Mapping[str, Any], report_path: Path) -> str:
    value = report.get("evaluation_run_id")
    if value:
        return str(value)
    stem = report_path.stem
    return stem.removeprefix("live_")


def _live_geometry_artifacts(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    artifacts: list[Mapping[str, Any]] = []
    for evidence in report.get("evidence", ()) or ():
        if not isinstance(evidence, Mapping):
            continue
        if evidence.get("source_kind") != "agent_v2.validate_geometry":
            continue
        observed = evidence.get("observed")
        if not isinstance(observed, Mapping):
            continue
        for artifact in observed.get("artifacts", ()) or ():
            if isinstance(artifact, Mapping):
                artifacts.append(artifact)
    return artifacts


def _has_nonempty_live_geometry(artifacts: list[Mapping[str, Any]]) -> bool:
    for artifact in artifacts:
        if artifact.get("valid") is not True:
            continue
        solid_count = artifact.get("solid_count")
        if isinstance(solid_count, bool):
            continue
        if isinstance(solid_count, (int, float)) and solid_count > 0:
            return True
    return False


def _live_visual_rendered(report: Mapping[str, Any]) -> bool:
    for event in report.get("timeline", ()) or ():
        if not isinstance(event, Mapping):
            continue
        if event.get("event_type") != "visual_validation_finished":
            continue
        payload = event.get("payload")
        if isinstance(payload, Mapping) and payload.get("status") == "rendered":
            return True
    return False


def _live_cad_test_gate(report: Mapping[str, Any]) -> dict[str, Any]:
    cad_test = report.get("cad_test")
    if not isinstance(cad_test, Mapping) or not cad_test:
        return {}
    delivery = cad_test.get("delivery")
    delivery = delivery if isinstance(delivery, Mapping) else {}
    gate: dict[str, Any] = {
        "cad_test_status": str(cad_test.get("status") or "unknown"),
        "native_delivery_verified": (
            True
            if delivery.get("status") == "passed"
            else False
            if delivery.get("status") == "failed"
            else None
        ),
    }
    for key in (
        "symmetric_difference_volume_mm3",
        "native_solids",
        "step_solids",
        "stl_facets",
        "stl_bounds_match",
    ):
        if key in delivery:
            gate[key] = delivery[key]
    return gate


def _process_evaluation(report: Mapping[str, Any]) -> dict[str, Any]:
    """Project live process evidence into one benchmark-row metric block."""

    calls = report.get("tool_calls")
    calls_available = isinstance(calls, list)
    calls = calls if calls_available else []
    failed_call_count = sum(
        1
        for call in calls
        if isinstance(call, Mapping)
        and str(call.get("status") or "").lower() in {"failed", "fail", "error"}
    )
    retry_call_count = sum(
        1
        for call in calls
        if isinstance(call, Mapping)
        and (
            bool(call.get("replayed"))
            or (
                isinstance(call.get("attempt"), (int, float))
                and not isinstance(call.get("attempt"), bool)
                and int(call.get("attempt")) > 1
            )
        )
    )
    profile = report.get("complexity_profile")
    operation = profile.get("operation") if isinstance(profile, Mapping) else None
    operation = operation if isinstance(operation, Mapping) else {}
    quality = report.get("quality_matrix")
    quality = quality if isinstance(quality, Mapping) else {}
    resource = report.get("resource_cost")
    resource = resource if isinstance(resource, Mapping) else {}
    duration = resource.get("duration")
    duration = duration if isinstance(duration, Mapping) else {}
    consistency = report.get("consistency")
    consistency = consistency if isinstance(consistency, Mapping) else {}
    repair_gain = report.get("repair_gain")
    repair_gain = repair_gain if isinstance(repair_gain, Mapping) else {}

    measured = bool(calls_available or operation or quality or resource)
    return {
        "status": "measured" if measured else "unavailable",
        "workflow_activity_count": operation.get("workflow_activity_count"),
        "cad_operation_count": operation.get("cad_operation_count"),
        "repair_count": operation.get("repair_count"),
        "candidate_count": operation.get("candidate_count"),
        "retry_call_count": retry_call_count if calls_available else None,
        "failed_call_count": failed_call_count if calls_available else None,
        "total_call_count": consistency.get("total_call_count", len(calls) if calls_available else None),
        "sequence_signature": consistency.get("sequence_signature"),
        "structural_signature": consistency.get("structural_signature"),
        "geometry_status": (
            quality.get("geometry", {}).get("status")
            if isinstance(quality.get("geometry"), Mapping)
            else "unavailable"
        ),
        "dfm_status": (
            quality.get("dfm", {}).get("status")
            if isinstance(quality.get("dfm"), Mapping)
            else "unavailable"
        ),
        "visual_status": (
            quality.get("visual", {}).get("status")
            if isinstance(quality.get("visual"), Mapping)
            else "unavailable"
        ),
        "lifecycle_status": (
            quality.get("lifecycle", {}).get("status")
            if isinstance(quality.get("lifecycle"), Mapping)
            else "unavailable"
        ),
        "total_duration_ms": resource.get(
            "total_duration_ms", report.get("metrics", {}).get("total_duration_ms")
            if isinstance(report.get("metrics"), Mapping)
            else None
        ),
        "total_duration_status": resource.get("status") if resource else None,
        "activity_duration_ms": duration.get("activity_duration_ms"),
        "duration_status": duration.get("status", "unavailable"),
        "repair_gain_status": repair_gain.get("status", "not_applicable"),
        "improved_check_count": len(repair_gain.get("improved_checks") or [])
        if isinstance(repair_gain.get("improved_checks"), list)
        else 0,
        "remaining_failure_count": len(repair_gain.get("remaining_failures") or [])
        if isinstance(repair_gain.get("remaining_failures"), list)
        else 0,
    }


_LIVE_EVALUATION_SNAPSHOT_FIELDS = (
    "workflow_id",
    "source",
    "status",
    "finished_at",
    "metrics",
    "tool_calls",
    "timeline",
    "evidence",
    "consistency",
    "resource_cost",
    "complexity_profile",
    "quality_matrix",
    "repair_gain",
)


def _live_evaluation_snapshot(
    report: Mapping[str, Any], *, status: str
) -> dict[str, Any]:
    """Embed developer-facing live evidence without deriving new measurements."""

    snapshot = {
        key: copy.deepcopy(report[key])
        for key in _LIVE_EVALUATION_SNAPSHOT_FIELDS
        if key in report
    }
    snapshot.setdefault("status", status)
    return snapshot


async def _attach_s5_dfm_evidence(
    row: dict[str, Any],
    report: Mapping[str, Any] | None,
    *,
    principal: Any,
    evidence_loader: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> None:
    """Attach only persisted DFM evidence selected into this exact revision."""
    if not isinstance(report, Mapping):
        return
    workflow_value = report.get("workflow_id")
    revision_id = row.get("candidate_revision_id") or report.get("candidate_revision_id")
    if not isinstance(workflow_value, str) or not isinstance(revision_id, str):
        return
    try:
        workflow_id = UUID(workflow_value)
    except (ValueError, TypeError, AttributeError):
        return
    timeline = report.get("timeline")
    if not isinstance(timeline, list):
        return
    evidence_ids = []
    for event in timeline:
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("event_type")
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        if event_type == "agent.validation_evidence.recorded" and payload.get("gate") == "dfm":
            evidence_id = payload.get("evidence_id")
        elif event_type == "dfm_validation_finished":
            evidence_id = payload.get("evidence_id")
        else:
            evidence_id = None
        if isinstance(evidence_id, str) and evidence_id not in evidence_ids:
            evidence_ids.append(evidence_id)
    if not evidence_ids:
        return
    if evidence_loader is None:
        from app.services.task_evidence import get_validation_evidence
        evidence_loader = get_validation_evidence
    selected = []
    for evidence_value in evidence_ids:
        try:
            evidence_id = UUID(evidence_value)
            evidence = await evidence_loader(principal, workflow_id, evidence_id)
        except (ValueError, TypeError, KeyError, PermissionError):
            continue
        except Exception:
            continue
        if (isinstance(evidence, Mapping)
                and evidence.get("gate") == "dfm"
                and evidence.get("workflow_run_id") == str(workflow_id)
                and evidence.get("selected_for_revision") is True
                and evidence.get("revision_id") == revision_id):
            selected.append(dict(evidence))
    if len(selected) == 1:
        row["dfm_acceptance"] = selected[0]
    elif len(selected) > 1:
        row["s5_evidence_status"] = "ambiguous_selected_dfm_evidence"


def _live_report_failure_message(report: Mapping[str, Any]) -> str | None:
    for event in report.get("timeline") or []:
        if not isinstance(event, Mapping) or event.get("event_type") != "operation_failed":
            continue
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            message = payload.get("error_message")
            if isinstance(message, str) and message.strip():
                return message.strip()
    for key in ("error_message", "error"):
        message = report.get(key)
        if isinstance(message, str) and message.strip():
            return message.strip()
    return None


def _artifact_gate_from_live_report(
    report: Mapping[str, Any], case: Mapping[str, Any]
) -> dict[str, Any]:
    artifacts = _live_geometry_artifacts(report)
    formats = {
        str(artifact.get("format", "")).casefold(): artifact
        for artifact in artifacts
    }
    cad_test_required = case.get("cad_test_required", True) is True
    if case.get("path") == "2d":
        dxf_readable = formats.get("dxf", {}).get("parseable") is True
        gate = {
            "source": "live_report",
            "dxf_readable": dxf_readable,
            "passed": dxf_readable,
        }
        cad_test_gate = _live_cad_test_gate(report)
        gate.update(cad_test_gate)
        if cad_test_gate and cad_test_required:
            gate["passed"] = gate["passed"] and (
                cad_test_gate.get("cad_test_status") == "passed"
            )
        return gate

    step_readable = formats.get("step", {}).get("parseable") is True
    stl_readable = formats.get("stl", {}).get("parseable") is True
    geometry_nonempty = _has_nonempty_live_geometry(artifacts)
    visual_rendered = _live_visual_rendered(report)
    gate = {
        "source": "live_report",
        "step_readable": step_readable,
        "stl_readable": stl_readable,
        "geometry_nonempty": geometry_nonempty,
        "visual_rendered": visual_rendered,
        "passed": (
            step_readable
            and stl_readable
            and geometry_nonempty
            and visual_rendered
        ),
    }
    cad_test_gate = _live_cad_test_gate(report)
    gate.update(cad_test_gate)
    if cad_test_gate and cad_test_required:
        gate["passed"] = bool(gate["passed"])
        gate["passed"] = gate["passed"] and (
            cad_test_gate.get("cad_test_status") == "passed"
            and cad_test_gate.get("native_delivery_verified") is True
        )
    return gate


def benchmark_row_from_live_report(
    *,
    case: Mapping[str, Any],
    response: GenerateResponse | Any,
    live_report: Mapping[str, Any] | None,
    report_path: Path | str,
    wall_time_ms: int | None = None,
) -> dict[str, Any]:
    """Add live-report provenance without turning incomplete evidence into pass."""

    path = Path(report_path)
    row = M.extract_metrics(response, dict(case), wall_time_ms=wall_time_ms)
    report = dict(live_report or {})
    status = str(report.get("status") or "missing")
    run_id = _run_id_from_report(report, path)
    artifact_gate = _artifact_gate_from_live_report(report, case)
    cad_test_gate_status = str(
        artifact_gate.get("cad_test_status") or "unavailable"
    ).casefold()
    row.update(
        {
            "live_evaluation_run_id": run_id,
            "live_report_path": str(path),
            "live_report_status": status,
            "source": dict(report.get("source") or {}),
            "candidate_revision_id": (
                str(report["candidate_revision_id"])
                if report.get("candidate_revision_id") is not None else None
            ),
            "task_status": getattr(response, "task_status", None),
            "artifact_gate": artifact_gate,
            "cad_test_gate_status": cad_test_gate_status,
            "process_evaluation": _process_evaluation(report),
            "live_evaluation": _live_evaluation_snapshot(report, status=status),
        }
    )
    cad_test = report.get("cad_test")
    if isinstance(cad_test, Mapping) and cad_test:
        row["cad_test"] = dict(cad_test)
        identity = cad_test.get("identity")
        if isinstance(identity, Mapping):
            for key in ("workflow_id", "candidate_revision_id", "worker_build_id"):
                value = identity.get(key)
                if value is not None:
                    row[key] = str(value)
    assembly_acceptance = report.get("assembly_acceptance")
    if isinstance(assembly_acceptance, Mapping):
        row["assembly_acceptance"] = dict(assembly_acceptance)
    cad_test_seal = report.get("cad_test_seal")
    if isinstance(cad_test_seal, Mapping):
        row["cad_test_seal"] = dict(cad_test_seal)
    cad_test_required = case.get("cad_test_required", True) is True
    row["evaluation_scope"] = "cad_test" if cad_test_required else "delivery_only"
    row["passed"] = live_execution_succeeded(row) and artifact_gate["passed"] and (
        not cad_test_required or cad_test_delivery_passed(row)
    )
    if status != "finished":
        row["live_report_error"] = _live_report_failure_message(report) or (
            "live report is missing" if status == "missing"
            else "live report is not finished" if status == "running"
            else f"live report {status}"
        )
    _apply_live_evaluation_outcomes(row, case)
    return row


def _apply_live_evaluation_outcomes(row: dict[str, Any], case: Mapping[str, Any]) -> None:
    from benchmark.cad_test_gate import current_model_verdict

    cad_test_required = case.get("cad_test_required", True) is True
    cad_test = row.get("cad_test")
    cad_test = cad_test if isinstance(cad_test, Mapping) else {}
    verdict = cad_test.get("verdict")
    model_verdict = current_model_verdict(row)
    row["cad_test_verdict"] = verdict if isinstance(verdict, bool) else None
    row["model_verdict"] = model_verdict if isinstance(model_verdict, bool) else None
    status = str(cad_test.get("status") or "").casefold()
    row["evaluation_status"] = (
        "scored" if isinstance(model_verdict, bool) and status in {"passed", "failed"}
        else "unavailable" if status in {"passed", "failed"}
        else "blocked" if status == "blocked"
        else "unavailable" if status in {"error", "unknown", "unavailable"}
        else "pending"
    ) if cad_test_required else "not_required"
    if row["evaluation_status"] == "pending" and row.get("live_report_error"):
        row["evaluation_status"] = "unavailable"
        report_status = row.get("live_report_status")
        if report_status == "finished":
            row["evaluation_reason"] = "cad_test_observation_timeout"
        elif report_status in {"failed", "error"}:
            row["evaluation_reason"] = "live_report_failed"
        else:
            row["evaluation_reason"] = "live_report_unavailable"
    delivery = cad_test.get("delivery")
    delivery = delivery if isinstance(delivery, Mapping) else {}
    row["delivery_status"] = (
        "not_applicable" if case.get("path") == "2d"
        else str(delivery.get("status") or "unavailable").casefold()
    )
    if cad_test_required:
        row["passed"] = (
            bool(live_execution_succeeded(row) and row["model_verdict"]
                 and row["artifact_gate"]["passed"] and cad_test_delivery_passed(row))
            if row["evaluation_status"] == "scored"
            else False
        )


async def _wait_for_report(
    path: Path,
    *,
    timeout_seconds: float,
    poll_seconds: float = 0.1,
    cad_test_required: bool = False,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_seconds
    finished_report = None
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                report = None
            if isinstance(report, dict) and report.get("status") in {
                "finished",
                "failed",
                "blocked",
                "cancelled",
                "error",
            }:
                if not cad_test_required or report["status"] != "finished":
                    return report
                if cad_test_observation_complete(report):
                    return report
                finished_report = report
        await asyncio.sleep(min(poll_seconds, max(0, deadline - time.monotonic())))
    return finished_report


async def run_live_case(
    case: Mapping[str, Any],
    *,
    context: LiveBenchmarkContext,
    repeat_index: int,
    submitter: Submitter = submit_durable_workflow,
    waiter: Waiter = wait_for_compatibility_response,
    confirmer: Confirmer = confirm_mcad_workflow,
) -> dict[str, Any]:
    """Run one benchmark case through durable admission and live evidence."""

    case_id = str(case["id"])
    started = time.monotonic()
    is_2d = case.get("path") == "2d"
    cad_test_required = case.get("cad_test_required", True) is True
    output_formats = ["dxf"] if is_2d else ["step", "stl"]
    stage_contracts = case.get("stage_contracts")
    s3_contract = stage_contracts.get("S3") if isinstance(stage_contracts, Mapping) else None
    s3_step_contract = (
        isinstance(s3_contract, Mapping)
        and s3_contract.get("schema_version") == "cadtest-s3-contract.v2"
        and s3_contract.get("artifact_format") == "step"
    )
    if cad_test_required and not is_2d and not s3_step_contract:
        output_formats.append("fcstd")
    submission = await submitter(
        context.principal,
        project_id=context.project_id,
        branch_id=context.branch_id,
        expected_base_revision_id=context.expected_base_revision_id,
        idempotency_key=f"benchmark:{context.run_id}:{case_id}:run-{repeat_index}",
        operation="generate",
        objective=str(case["description"]),
        output_formats=output_formats,
        modeling_backend="freecad" if cad_test_required and not is_2d else "auto",
        source_kind="benchmark",
        source_id=case_id,
        source_dataset_hash=context.dataset_hash,
        source_modeling_path=str(case.get("path") or "extrude_cut"),
        source_worker_build_id=context.worker_build_id,
    )
    response = await waiter(
        context.principal,
        submission,
        timeout_seconds=context.timeout_seconds,
    )
    if bool(getattr(response, "needs_confirmation", False)):
        await confirmer(
            submission.workflow_run_id,
            accepted=True,
            note="benchmark live observation",
            workflow_kind="mcad.agent.v2.generate",
        )
        response = await waiter(
            context.principal,
            submission,
            timeout_seconds=context.timeout_seconds,
        )
    workflow_id = str(submission.workflow_run_id)
    evaluation_run_id = evaluation_run_id_for_workflow(workflow_id)
    report_path = FileEvaluationStore(context.report_root).path_for(evaluation_run_id)
    report = await _wait_for_report(
        report_path,
        timeout_seconds=(context.cad_test_timeout_seconds or context.timeout_seconds) if cad_test_required else context.timeout_seconds,
        cad_test_required=cad_test_required,
    )
    row = benchmark_row_from_live_report(
        case=case,
        response=response,
        live_report=report,
        report_path=report_path,
        wall_time_ms=int((time.monotonic() - started) * 1000),
    )
    if isinstance(stage_contracts, Mapping) and isinstance(stage_contracts.get("S5"), Mapping):
        await _attach_s5_dfm_evidence(row, report, principal=context.principal)
    if (
        row["evaluation_scope"] == "cad_test"
        and row["live_report_status"] == "finished"
        and row["cad_test_gate_status"] not in CAD_TEST_TERMINAL_STATUSES
    ):
        row["live_report_error"] = "CADTest observation did not reach a terminal result before the deadline"
    _apply_live_evaluation_outcomes(row, case)
    return row
