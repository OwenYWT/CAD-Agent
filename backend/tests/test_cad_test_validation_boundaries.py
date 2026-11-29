import hashlib
import json
import multiprocessing
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.evaluation.cad_test_evidence import normalize_cad_test_result
from app.evaluation.session import EvaluationSession
from app.evaluation.store import FileEvaluationStore
from benchmark.live import benchmark_row_from_live_report
from benchmark.cad_test_report import _strict_run_passed


def passing_result():
    return {
        "status": "pass", "workflow_id": "workflow", "candidate_revision_id": "revision",
        "case_id": "case", "artifact_sha256": "a" * 64, "delivery_verified": True,
        "scorer_image": "sha256:" + "b" * 64,
        "score": {"passed": True, "geometry_valid": True, "requirements_passed": 1,
                  "requirements_total": 1, "artifact_sha256": "a" * 64},
    }


def create_store(root):
    store = FileEvaluationStore(root)
    store.create(EvaluationSession.create(
        mode="observe", evaluation_run_id="live-workflow", workflow_id="workflow",
        source_kind="benchmark", source_id="case",
    ))
    store.update_identity("live-workflow", candidate_revision_id="revision")
    return store


@pytest.mark.parametrize("task_status", ["succeeded", "failed", "cancelled", "timed_out"])
@pytest.mark.parametrize("report_status", ["finished", "failed", "cancelled"])
def test_final_pass_requires_successful_task_and_finished_report(tmp_path, task_status, report_status, current_reference_evidence):
    report = {
        "status": report_status, "cad_test": {
            **normalize_cad_test_result(passing_result()), **current_reference_evidence(),
        },
        "evidence": [{"source_kind": "agent_v2.validate_geometry", "observed": {
            "artifacts": [{"format": "step", "parseable": True, "valid": True, "solid_count": 1},
                          {"format": "stl", "parseable": True}],
        }}],
        "timeline": [{"event_type": "visual_validation_finished", "payload": {"status": "rendered"}}],
    }
    row = benchmark_row_from_live_report(
        case={"id": "case", "path": "3d"},
        response=SimpleNamespace(success=task_status == "succeeded", task_status=task_status),
        live_report=report, report_path=tmp_path / "report.json",
    )
    expected = task_status == "succeeded" and report_status == "finished"
    assert row["passed"] is expected
    assert _strict_run_passed(row) is expected


def test_late_diagnostic_preserves_score_and_records_history(tmp_path):
    store = create_store(tmp_path)
    store.attach_cad_test_result("live-workflow", passing_result())
    store.attach_cad_test_result("live-workflow", {"status": "blocked", "reason": "late_failure"})
    report = json.loads(store.path_for("live-workflow").read_bytes())
    assert report["cad_test"]["status"] == "passed"
    assert [item["evidence"]["status"] for item in report["cad_test_history"]] == ["passed", "blocked"]
    assert report["cad_test_history"][-1]["applied"] is False
    assert report["timeline"][-1]["payload"]["status"] == "passed"
    assert report["timeline"][-1]["payload"]["attempt_status"] == "blocked"


def test_retry_can_recover_but_conflicting_scored_verdict_is_not_silently_replaced(tmp_path):
    store = create_store(tmp_path)
    store.attach_cad_test_result("live-workflow", {"status": "blocked", "reason": "temporary"})
    store.attach_cad_test_result("live-workflow", passing_result())
    store.attach_cad_test_result("live-workflow", passing_result())
    failed = passing_result()
    failed["score"] = {**failed["score"], "passed": False, "requirements_passed": 0}
    failed["status"] = "fail"
    store.attach_cad_test_result("live-workflow", failed)
    report = json.loads(store.path_for("live-workflow").read_bytes())
    assert report["cad_test"]["status"] == "blocked"
    assert report["cad_test"]["reason"] == "cad_test_conflicting_scored_results"
    assert len(report["cad_test_history"]) == 3
    assert len(report["timeline"]) == 3
    assert report["timeline"][-1]["payload"]["reason"] == "cad_test_conflicting_scored_results"


def test_score_receipt_and_verdict_are_committed_in_one_snapshot(tmp_path, monkeypatch):
    store = create_store(tmp_path)
    snapshots = []
    original = store._write

    def write(target, report):
        snapshots.append(report)
        return original(target, report)

    monkeypatch.setattr(store, "_write", write)
    store.attach_cad_test_result(evaluation_run_id="live-workflow", result=passing_result())
    assert len(snapshots) == 1
    assert snapshots[0]["cad_test"]["status"] == "passed"
    assert snapshots[0]["timeline"][-1]["payload"]["status"] == "passed"


def test_seal_build_identity_is_immutable(tmp_path):
    store = create_store(tmp_path)
    store.record_cad_test_seal("live-workflow", candidate_revision_id="revision", artifacts={},
                               worker_build_id="original")
    with pytest.raises(ValueError, match="cannot be replaced"):
        store.record_cad_test_seal("live-workflow", candidate_revision_id="revision", artifacts={},
                                   worker_build_id="replacement")


def test_equivalent_recheck_preserves_score_and_audits_measurement_noise(tmp_path):
    store = create_store(tmp_path)
    original = passing_result()
    original["native_delivery"] = {"passed": True, "symmetric_difference_volume_mm3": 0.0}
    store.attach_cad_test_result("live-workflow", original)
    repeated = passing_result()
    repeated["native_delivery"] = {"passed": True, "symmetric_difference_volume_mm3": 1e-10}
    store.attach_cad_test_result("live-workflow", repeated)
    report = json.loads(store.path_for("live-workflow").read_bytes())
    assert report["cad_test"]["status"] == "passed"
    assert len(report["cad_test_history"]) == 2
    assert report["cad_test_history"][-1]["applied"] is False


def _transaction_writer(root, role, first_read, release, second_read, second_ready):
    store = FileEvaluationStore(Path(root))
    original = store._read

    def read(target):
        report = original(target)
        if role == "seal":
            first_read.set()
            assert release.wait(15)
        else:
            second_read.set()
        return report

    store._read = read
    if role == "seal":
        store.record_cad_test_seal("live-workflow", candidate_revision_id="revision", artifacts={})
    else:
        second_ready.set()
        store.append_event("live-workflow", event_type="concurrent_event")


def test_report_transactions_serialize_across_processes(tmp_path):
    store = create_store(tmp_path)
    context = multiprocessing.get_context("spawn")
    first_read, release, second_read, second_ready = (context.Event() for _ in range(4))
    children = [context.Process(target=_transaction_writer,
                args=(str(tmp_path), role, first_read, release, second_read, second_ready))
                for role in ("seal", "event")]
    try:
        children[0].start()
        assert first_read.wait(15)
        children[1].start()
        assert second_ready.wait(15)
        premature_read = second_read.wait(1)
        release.set()
        for child in children:
            child.join(20)
            assert child.exitcode == 0
        assert not premature_read
        report = json.loads(store.path_for("live-workflow").read_bytes())
        assert report["cad_test_seal"]["candidate_revision_id"] == "revision"
        assert len(report["timeline"]) == 1
    finally:
        release.set()
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", [None, "stale", "current"])
@pytest.mark.parametrize("evaluator", [None, "stale", "current"])
async def test_producer_identity_cannot_be_replaced_by_evaluator_environment(tmp_path, monkeypatch, producer, evaluator):
    from app.evaluation import cad_test_observer as observer, integration
    from app.evaluation.cad_test_runner import CadTestRunnerConfig

    monkeypatch.setenv("CAD_EVALUATION_MODE", "observe")
    if evaluator is None:
        monkeypatch.delenv("TEMPORAL_WORKER_BUILD_ID", raising=False)
    else:
        monkeypatch.setenv("TEMPORAL_WORKER_BUILD_ID", evaluator)
    store = FileEvaluationStore(tmp_path)
    store.create(EvaluationSession.create(
        mode="observe", evaluation_run_id="live-workflow", workflow_id="workflow",
        source_kind="benchmark", source_id="case", source_metadata={
            "modeling_path": "2d", "expected_worker_build_id": "current",
        },
    ))
    store.update_identity("live-workflow", candidate_revision_id="revision")
    content = b"sealed dxf"
    digest = hashlib.sha256(content).hexdigest()

    async def download(key, destination, **kwargs):
        destination.write_bytes(content)
        return {"sha256": digest, "size_bytes": len(content)}

    calls = []

    def score(**kwargs):
        calls.append(kwargs)
        result = passing_result()
        result["artifact_sha256"] = digest
        result["score"]["artifact_sha256"] = digest
        return result

    monkeypatch.setattr(observer, "download_object", download)
    monkeypatch.setattr(integration, "run_cad_test_bundle", score)
    await observer.observe_sealed_candidate(
        {"workflow_run_id": "workflow"},
        {"status": "succeeded", "candidate_revision_id": "revision", "worker_build_id": producer,
         "artifacts": [{"artifact_kind": "dxf", "object_key": "dxf", "sha256": digest,
                        "size_bytes": len(content)}]},
        root=tmp_path, config=CadTestRunnerConfig(root=tmp_path / "scoring"),
    )
    report = json.loads(store.path_for("live-workflow").read_bytes())
    evidence = report["cad_test"]
    assert evidence["identity"]["worker_build_id"] == producer
    assert evidence["identity"]["evaluator_build_id"] == evaluator
    expected_pass = producer == "current" and evaluator == "current"
    assert bool(calls) is expected_pass
    assert evidence["status"] == ("passed" if expected_pass else "blocked")
