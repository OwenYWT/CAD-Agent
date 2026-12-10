"""Cross-process local store for live evaluation report snapshots."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from filelock import FileLock
from .contracts import EvaluationEvidence, LiveEventStatus, validate_payload, utc_now
from .consistency import summarize_tool_calls
from .complexity_profile import build_complexity_profile, build_quality_matrix
from .cad_test_evidence import cad_test_quality_projection, merge_cad_test_attempt
from .repair_gain import build_repair_gain
from .resource_cost import build_resource_cost
from .session import EvaluationSession
from .writer import markdown_path_for_json, report_path, write_report_payload


@dataclass(frozen=True)
class CadTestAttachmentReceipt:
    evaluation_run_id: str
    report_path: Path
    attempt: dict[str, Any]
    canonical: dict[str, Any]
    replayed: bool

    @property
    def observation(self) -> dict[str, Any]:
        if self.canonical.get("reason") == "cad_test_conflicting_scored_results":
            return deepcopy(self.canonical)
        return deepcopy(self.attempt["evidence"])


def _report_transaction(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        identity = args[0] if args else kwargs.get("evaluation_run_id", kwargs.get("session"))
        run_id = identity.evaluation_run_id if isinstance(identity, EvaluationSession) else identity
        target = self.path_for(run_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(target) + ".lock", timeout=60):
            return method(self, *args, **kwargs)
    return locked


class FileEvaluationStore:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, evaluation_run_id: str) -> Path:
        return report_path(self.root, evaluation_run_id)

    @_report_transaction
    def create(self, session: EvaluationSession) -> Path:
        target = self.path_for(session.evaluation_run_id)
        if target.exists():
            if not markdown_path_for_json(target).exists():
                self._write_human_report(self._read(target), target)
            return target
        return self._write(target, session.to_report())

    @_report_transaction
    def append_event(
        self,
        evaluation_run_id: str,
        *,
        event_type: str,
        status: LiveEventStatus | str = LiveEventStatus.UNKNOWN,
        payload: dict[str, Any] | None = None,
        evidence_ids: tuple[str, ...] | list[str] = (),
        event_id: str | None = None,
    ) -> Path:
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        events = report.setdefault("timeline", [])
        event_identity = event_id or str(uuid4())
        if any(item.get("event_id") == event_identity for item in events):
            return target
        event_payload = dict(payload or {})
        events.append(
            {
                "event_id": event_identity,
                "event_type": event_type,
                "occurred_at": utc_now(),
                "sequence": len(events) + 1,
                "request_id": report.get("request_id"),
                "task_id": report.get("task_id"),
                "workflow_id": report.get("workflow_id"),
                "base_revision_id": report.get("base_revision_id"),
                "source_revision_id": report.get("source_revision_id"),
                "candidate_build_id": report.get("candidate_build_id"),
                "candidate_revision_id": report.get("candidate_revision_id"),
                "change_set_id": report.get("change_set_id"),
                "status": LiveEventStatus(status).value,
                "evidence_ids": list(evidence_ids),
                "payload": event_payload,
            }
        )
        duration_ms = event_payload.get("duration_ms")
        if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
            metrics = report.setdefault("metrics", {})
            metrics["total_duration_ms"] = int(metrics.get("total_duration_ms") or 0) + max(
                0, int(duration_ms)
            )
        return self._write(target, report)

    @_report_transaction
    def add_evidence(self, evaluation_run_id: str, evidence: EvaluationEvidence) -> Path:
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        evidence_rows = report.setdefault("evidence", [])
        if not any(item.get("evidence_id") == evidence.evidence_id for item in evidence_rows):
            evidence_rows.append(evidence.to_dict())
            return self._write(target, report)
        return target

    @_report_transaction
    def attach_cad_test_result(
        self,
        evaluation_run_id: str,
        result: Mapping[str, Any] | None,
        *,
        expected_artifact_sha256: str | None = None,
        expected_case_id: str | None = None,
        expected_dataset_hash: str | None = None,
        return_receipt: bool = False,
    ) -> Path | CadTestAttachmentReceipt:
        """Attach independent CADTest evidence without changing business state."""
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        merged, current_attempt, replayed = merge_cad_test_attempt(
            report, result,
            expected_artifact_sha256=expected_artifact_sha256,
            expected_case_id=expected_case_id,
            expected_dataset_hash=expected_dataset_hash,
        )
        history = merged.get("cad_test_history") or []
        if history != report.get("cad_test_history", []) or merged.get("cad_test") != report.get("cad_test"):
            attempt = current_attempt
            active = merged["cad_test"]
            events = merged.setdefault("timeline", [])
            events.append({
                "event_id": (f"{evaluation_run_id}:cad-test:{attempt['attempt_id']}"
                             + (f":projection:{len(events) + 1}" if replayed else "")),
                "event_type": "cad_test_finished", "occurred_at": utc_now() if replayed else attempt["recorded_at"],
                "sequence": len(events) + 1,
                **{key: merged.get(key) for key in (
                    "request_id", "task_id", "workflow_id", "base_revision_id",
                    "source_revision_id", "candidate_build_id", "candidate_revision_id", "change_set_id",
                )},
                "status": {"passed": "pass", "failed": "fail", "not_applicable": "skipped",
                           "error": "error", "blocked": "blocked"}.get(active["status"], "unknown"),
                "evidence_ids": [],
                "payload": {"case_id": active.get("case", {}).get("id"),
                            "status": active["status"], "reason": active.get("reason"),
                            "attempt_id": attempt["attempt_id"], "applied": attempt["applied"],
                            "attempt_status": attempt["evidence"]["status"]},
            })
        self._write(target, merged)
        if return_receipt:
            return CadTestAttachmentReceipt(
                evaluation_run_id, target, current_attempt, deepcopy(merged["cad_test"]), replayed,
            )
        return target

    @_report_transaction
    def attach_assembly_acceptance(
        self,
        evaluation_run_id: str,
        receipt: Mapping[str, Any],
    ) -> Path:
        """Attach an S3 receipt only to its exact live attempt identity."""
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        source = report.get("source")
        workflow_id = report.get("workflow_id")
        candidate_revision_id = report.get("candidate_revision_id")
        if not isinstance(source, Mapping):
            raise ValueError("S3 receipt source identity is missing")
        expected = {
            "case_id": str(source.get("id") or ""),
            "dataset_hash": source.get("dataset_hash"),
            "workflow_id": workflow_id,
            "candidate_revision_id": candidate_revision_id,
        }
        if any(not value or receipt.get(key) != value for key, value in expected.items()):
            raise ValueError("S3 receipt identity does not match live attempt")
        previous = report.get("assembly_acceptance")
        if previous is not None and previous != dict(receipt):
            raise ValueError("S3 receipt for this live attempt cannot be replaced")
        report["assembly_acceptance"] = dict(receipt)
        return self._write(target, report)

    @_report_transaction
    def record_cad_test_seal(
        self,
        evaluation_run_id: str,
        *,
        candidate_revision_id: str,
        artifacts: Mapping[str, Mapping[str, Any]],
        worker_build_id: str | None = None,
    ) -> None:
        """Persist the worker's bounded projection of the committed seal."""
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        if report.get("candidate_revision_id") not in (None, candidate_revision_id):
            raise ValueError("CADTest seal disagrees with report candidate")
        seal = {"candidate_revision_id": candidate_revision_id, "artifacts": dict(artifacts),
                "worker_build_id": worker_build_id}
        previous = report.get("cad_test_seal")
        if previous is not None and previous != seal:
            raise ValueError("CADTest seal facts cannot be replaced")
        if previous is None:
            report["cad_test_seal"] = seal
            self._write(target, report)

    def cad_test_seal(self, evaluation_run_id: str) -> Mapping[str, Any]:
        report = self._read(self.path_for(evaluation_run_id))
        seal = report.get("cad_test_seal")
        if not isinstance(seal, Mapping) or report.get("candidate_revision_id") not in (
            None, seal.get("candidate_revision_id"),
        ):
            return {}
        return seal

    @_report_transaction
    def append_tool_call(
        self,
        evaluation_run_id: str,
        call: dict[str, Any],
    ) -> Path:
        validate_payload(call)
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        calls = report.setdefault("tool_calls", [])
        call_id = str(call.get("call_id") or "")
        if call_id and any(item.get("call_id") == call_id for item in calls):
            return target
        stored = dict(call)
        stored.setdefault("sequence", len(calls) + 1)
        calls.append(stored)
        metrics = report.setdefault("metrics", {})
        metrics["total_call_count"] = len(calls)
        kind = str(stored.get("call_kind") or "unknown")
        metric_key = {
            "workflow_activity": "activity_count",
            "model_tool": "model_tool_count",
            "cad_operation": "cad_operation_count",
        }.get(kind, f"{kind}_count")
        metrics[metric_key] = int(metrics.get(metric_key) or 0) + 1
        if str(stored.get("status") or "").lower() in {"error", "failed", "fail"}:
            metrics["failed_call_count"] = int(metrics.get("failed_call_count") or 0) + 1
        if str(stored.get("name") or "").startswith("agent_v2.repair_"):
            metrics["repair_call_count"] = int(metrics.get("repair_call_count") or 0) + 1
        if bool(stored.get("replayed")) or int(stored.get("attempt") or 1) > 1:
            metrics["retry_call_count"] = int(metrics.get("retry_call_count") or 0) + 1
        report["consistency"] = summarize_tool_calls(calls)
        return self._write(target, report)

    @_report_transaction
    def update_identity(self, evaluation_run_id: str, **identity: str | None) -> Path:
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        allowed = {
            "request_id",
            "task_id",
            "workflow_id",
            "base_revision_id",
            "source_revision_id",
            "candidate_build_id",
            "candidate_revision_id",
            "change_set_id",
        }
        unknown = set(identity).difference(allowed)
        if unknown:
            raise ValueError(f"unsupported evaluation identity: {sorted(unknown)}")
        for key, value in identity.items():
            if value is not None:
                report[key] = value
        return self._write(target, report)

    @_report_transaction
    def finish(self, evaluation_run_id: str, status: str = "finished") -> Path:
        target = self.path_for(evaluation_run_id)
        report = self._read(target)
        report["status"] = status
        report["finished_at"] = utc_now()
        report["repair_gain"] = build_repair_gain(report)
        report["resource_cost"] = build_resource_cost(report)
        report["complexity_profile"] = build_complexity_profile(
            report, repair_gain=report["repair_gain"]
        )
        report["quality_matrix"] = build_quality_matrix(report)
        cad_test = report.get("cad_test")
        if isinstance(cad_test, Mapping) and cad_test.get("status"):
            report["quality_matrix"]["cad_test"] = cad_test_quality_projection(cad_test)
        return self._write(target, report)

    @staticmethod
    def _read(target: Path) -> dict[str, Any]:
        return json.loads(target.read_text(encoding="utf-8"))

    @staticmethod
    def _write(target: Path, payload: dict[str, Any]) -> Path:
        return write_report_payload(payload, target)

    @staticmethod
    def _write_human_report(payload: dict[str, Any], target: Path) -> Path:
        from .human_report import render_human_report

        markdown_target = target.with_suffix(".md")
        markdown_target.parent.mkdir(parents=True, exist_ok=True)
        temporary = markdown_target.with_name(f".{markdown_target.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(
                render_human_report(payload), encoding="utf-8", newline="\n"
            )
            temporary.replace(markdown_target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return markdown_target
