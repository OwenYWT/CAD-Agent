from copy import deepcopy
import json

import pytest

from app.evaluation.cad_test_evidence import merge_cad_test_attempt, normalize_cad_test_result
from app.evaluation.store import FileEvaluationStore
from benchmark.cad_test_gate import current_model_verdict


IMAGE = "sha256:" + "a" * 64


def _result(image=IMAGE, passed=True):
    return {
        "status": "pass" if passed else "fail", "case_id": "case", "workflow_id": "workflow",
        "candidate_revision_id": "revision", "artifact_sha256": "b" * 64,
        "scorer_artifact_sha256": "b" * 64, "dataset_hash": "c" * 64,
        "scorer_image": image, "delivery_verified": True,
        "score": {"passed": passed, "geometry_valid": True,
                  "requirements_passed": int(passed), "requirements_total": 1,
                  "checks": [{"id": "dxf.reference_geometry.v1", "role": "required",
                              "status": "pass" if passed else "fail"}]},
    }


def _report():
    return {"workflow_id": "workflow", "candidate_revision_id": "revision", "status": "finished",
            "source": {"kind": "benchmark", "id": "case", "dataset_hash": "c" * 64,
                       "modeling_path": "2d"}}


def _evidence(result):
    return normalize_cad_test_result(result, expected_workflow_id="workflow",
                                     expected_candidate_revision_id="revision")


def _history(evidence, sequence):
    import hashlib
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"attempt_id": digest, "sequence": sequence, "recorded_at": "2026-12-01T00:00:00Z",
            "applied": True, "evidence": deepcopy(evidence)}


@pytest.mark.parametrize("legacy_image", [None, "sandbox:latest", "sha256:bad"])
@pytest.mark.parametrize("passed", [True, False])
def test_current_score_supersedes_legacy_image_without_rewriting_history(legacy_image, passed):
    legacy = _evidence(_result(legacy_image, not passed))
    report = {**_report(), "cad_test": legacy}
    before = deepcopy(report)
    merged, attempt, replayed = merge_cad_test_attempt(report, _result(passed=passed))
    assert merged["cad_test"]["status"] == ("passed" if passed else "failed")
    assert merged["quality_matrix"]["cad_test"]["status"] == merged["cad_test"]["status"]
    assert merged["cad_test_history"][0]["evidence"] == legacy
    assert attempt["applied"] is True and replayed is False
    assert report == before


@pytest.mark.parametrize("legacy_first", [True, False])
def test_replay_repairs_legacy_image_conflict_without_new_attempt(tmp_path, legacy_first):
    current = _evidence(_result())
    legacy = _evidence(_result(None))
    ordered = [legacy, current] if legacy_first else [current, legacy]
    conflict = {**deepcopy(ordered[0]), "status": "blocked", "verdict": None,
                "model_verdict": None, "reason": "cad_test_conflicting_scored_results"}
    history = [_history(evidence, index + 1) for index, evidence in enumerate(ordered)]
    report = {**_report(), "cad_test": conflict, "cad_test_history": history}
    store = FileEvaluationStore(tmp_path)
    target = store.path_for("migration")
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(report), encoding="utf-8")
    receipt = store.attach_cad_test_result("migration", _result(), return_receipt=True)
    repaired = json.loads(target.read_bytes())
    assert receipt.replayed is True
    assert receipt.canonical["status"] == "passed"
    assert receipt.observation["status"] == "passed"
    assert repaired["cad_test_history"] == history
    assert repaired["timeline"][-1]["payload"]["status"] == "passed"
    assert repaired["timeline"][-1]["payload"]["attempt_id"] == receipt.attempt["attempt_id"]
    assert repaired["timeline"][-1]["event_id"] != f"migration:cad-test:{receipt.attempt['attempt_id']}"
    second = store.attach_cad_test_result("migration", _result(), return_receipt=True)
    assert second.canonical == receipt.canonical
    assert len(json.loads(target.read_bytes())["timeline"]) == 1


@pytest.mark.parametrize("change", ["image", "verdict"])
def test_migration_preserves_conflicts_between_complete_scores(change):
    legacy = _evidence(_result(None))
    report, _, _ = merge_cad_test_attempt({**_report(), "cad_test": legacy}, _result())
    changed = _result("sha256:" + "d" * 64) if change == "image" else _result(passed=False)
    report, _, _ = merge_cad_test_attempt(report, changed)
    for result in (_result(), changed, _result(None)):
        report, _, _ = merge_cad_test_attempt(report, result)
        assert report["cad_test"]["status"] == "blocked"
        assert report["cad_test"]["reason"] == "cad_test_conflicting_scored_results"
    assert len(report["cad_test_history"]) == 4
    assert report["cad_test_history"][-1]["evidence"]["reason"] == "cad_test_scorer_identity_unavailable"


@pytest.mark.parametrize("image", [None, "sandbox:latest", "sha256:bad"])
def test_unpinned_score_cannot_become_current_or_enter_metrics(image):
    from benchmark.metrics import aggregate_case

    evidence = _evidence(_result(image))
    assert current_model_verdict({**_report(), "cad_test": evidence}) is None
    summary = aggregate_case([{
        **_report(), "cad_test": evidence, "evaluation_scope": "cad_test", "executed": True,
        "passed": True, "model_verdict": True, "wall_time_ms": 0,
    }])
    assert summary["pass@1"]["mean"] is None
    assert summary["candidate_counts"]["scored"] == 0
    merged, attempt, _ = merge_cad_test_attempt(_report(), _result(image))
    assert merged["cad_test"]["status"] == "blocked"
    assert merged["cad_test"]["reason"] == "cad_test_scorer_identity_unavailable"
    assert attempt["evidence"]["model_verdict"] is None


@pytest.mark.parametrize("history_kind", ["legacy", "legacy-conflict", "current", "real-conflict"])
def test_worker_retries_legacy_image_evidence(tmp_path, monkeypatch, history_kind):
    from app.evaluation.cad_test_observer import cad_test_observation_recorded
    monkeypatch.setenv("CAD_EVALUATION_REPORT_ROOT", str(tmp_path))
    current = _evidence(_result())
    legacy = _evidence(_result(None))
    report = {**_report(), "cad_test": legacy if history_kind == "legacy" else current}
    if history_kind.endswith("conflict"):
        other = legacy if history_kind == "legacy-conflict" else _evidence(_result(passed=False))
        report["cad_test_history"] = [_history(current, 1), _history(other, 2)]
        report["cad_test"] = {**current, "status": "blocked", "verdict": None,
                              "model_verdict": None, "reason": "cad_test_conflicting_scored_results"}
    target = FileEvaluationStore(tmp_path).path_for("live-workflow")
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(report), encoding="utf-8")
    recorded = cad_test_observation_recorded({"workflow_run_id": "workflow"},
                                            {"candidate_revision_id": "revision"})
    assert recorded is (history_kind in {"current", "real-conflict"})


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_status", ["passed", "blocked"])
async def test_batch_waits_for_current_score_after_legacy_image_snapshot(tmp_path, legacy_status):
    import asyncio
    from benchmark.live import _wait_for_report

    path = tmp_path / "report.json"
    legacy = _evidence(_result(None))
    if legacy_status == "blocked":
        legacy.update(status="blocked", verdict=None, model_verdict=None,
                      reason="cad_test_conflicting_scored_results")
    path.write_text(json.dumps({**_report(), "cad_test": legacy}), encoding="utf-8")

    async def rescore():
        await asyncio.sleep(0.03)
        path.write_text(json.dumps({**_report(), "cad_test": _evidence(_result())}), encoding="utf-8")

    writer = asyncio.create_task(rescore())
    try:
        snapshot = await _wait_for_report(path, timeout_seconds=1, poll_seconds=0.001, cad_test_required=True)
        assert snapshot["cad_test"]["case"]["scorer_image"] == IMAGE
        assert snapshot["cad_test"]["status"] == "passed"
    finally:
        await writer
