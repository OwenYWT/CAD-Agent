import hashlib
import json

import pytest

from app.evaluation import cad_test_observer, integration
from app.evaluation.cad_test_runner import CadTestRunnerConfig
from app.evaluation.session import EvaluationSession
from app.evaluation.store import FileEvaluationStore
from app.workflows import activities
from benchmark import cad_test_live


def _setup(tmp_path, monkeypatch, *, route="2d"):
    monkeypatch.setenv("CAD_EVALUATION_MODE", "observe")
    monkeypatch.setenv("CAD_EVALUATION_REPORT_ROOT", str(tmp_path))
    monkeypatch.setenv("TEMPORAL_WORKER_BUILD_ID", "current")
    store = FileEvaluationStore(tmp_path)
    store.create(EvaluationSession.create(
        mode="observe", evaluation_run_id="live-workflow", workflow_id="workflow",
        source_kind="benchmark", source_id="case",
        source_metadata={"modeling_path": route, "expected_worker_build_id": "current"},
    ))
    store.update_identity("live-workflow", candidate_revision_id="revision")
    return store


def _score(passed=True):
    return {
        "status": "pass" if passed else "fail", "case_id": "case",
        "workflow_id": "workflow", "candidate_revision_id": "revision",
        "delivery_verified": True,
        "scorer_image": "sha256:" + "a" * 64,
        "score": {"passed": passed, "geometry_valid": True,
                  "requirements_passed": int(passed), "requirements_total": 1},
    }


@pytest.mark.parametrize("bundle", [False, True])
@pytest.mark.parametrize("latest", ["correct", "swapped-artifact", "wrong-case", "stale-evaluator"])
def test_cli_reports_current_attachment_without_losing_canonical_score(
    tmp_path, monkeypatch, capsys, latest, bundle,
):
    store = _setup(tmp_path, monkeypatch, route="extrude_cut" if bundle else "2d")
    artifact = tmp_path / ("candidate.step" if bundle else "candidate.dxf")
    artifact.write_bytes(b"sealed artifact")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifacts = {"step" if bundle else "dxf": artifact}
    if bundle:
        for kind in ("fcstd", "stl"):
            path = tmp_path / f"candidate.{kind}"
            path.write_bytes(kind.encode())
            artifacts[kind] = path
    store.record_cad_test_seal(
        "live-workflow", candidate_revision_id="revision", worker_build_id="current",
        artifacts={kind: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "size_bytes": path.stat().st_size} for kind, path in artifacts.items()},
    )
    calls = []

    def score(**kwargs):
        calls.append(kwargs)
        return {**_score(), "artifact_sha256": digest,
                "score": {**_score()["score"], "artifact_sha256": digest}}

    monkeypatch.setattr(integration, "run_cad_test_bundle", score)
    config = CadTestRunnerConfig(root=tmp_path / "scoring")
    monkeypatch.setattr(cad_test_live, "resolve_live_cli_config", lambda **kwargs: (config, tmp_path))
    arguments = ["--artifact", str(artifact), "--case", "case", "--workflow-id", "workflow",
                 "--candidate-revision-id", "revision"]
    if bundle:
        arguments.extend(["--fcstd", str(artifacts["fcstd"]), "--stl", str(artifacts["stl"])])
    assert cad_test_live.main(arguments) == 0
    first = json.loads(capsys.readouterr().out)
    if latest == "swapped-artifact":
        artifact.write_bytes(b"replaced artifact")
    elif latest == "wrong-case":
        arguments[arguments.index("--case") + 1] = "other-case"
    elif latest == "stale-evaluator":
        monkeypatch.setenv("TEMPORAL_WORKER_BUILD_ID", "stale")
    for repetition in range(2):
        assert cad_test_live.main(arguments) == (0 if latest == "correct" else 1)
        output = json.loads(capsys.readouterr().out)
        assert output["cad_test"]["status"] == ("passed" if latest == "correct" else "blocked")
        assert output["canonical_cad_test"]["status"] == "passed"
        assert output["attachment"]["attempt_id"]
        assert output["attachment"]["replayed"] is (latest == "correct" or repetition == 1)
        if latest == "correct":
            assert output["attachment"]["attempt_id"] == first["attachment"]["attempt_id"]
    assert len(calls) == (3 if latest == "correct" else 1)
    assert json.loads(store.path_for("live-workflow").read_bytes())["cad_test"]["status"] == "passed"


@pytest.mark.parametrize("initial", ["absent", "passed", "failed", "blocked", "error", "conflict"])
@pytest.mark.asyncio
async def test_activity_retries_diagnostics_but_deduplicates_scores(tmp_path, monkeypatch, initial):
    store = _setup(tmp_path, monkeypatch)
    if initial in {"passed", "failed", "conflict"}:
        store.attach_cad_test_result("live-workflow", _score(initial != "failed"))
        if initial == "conflict":
            store.attach_cad_test_result("live-workflow", _score(False))
    elif initial != "absent":
        integration.attach_cad_test_observation(
            {"workflow_run_id": "workflow", "candidate_revision_id": "revision"},
            {"status": initial, "reason": "cad_test_sealed_artifact_identity_unavailable",
             "workflow_id": "workflow", "candidate_revision_id": "revision", "case_id": "case"},
            root=tmp_path,
        )
    observed = []

    async def observe(payload, result):
        observed.append(result)
        store.attach_cad_test_result("live-workflow", _score())

    monkeypatch.setattr(activities, "observe_sealed_candidate", observe)
    worker = object.__new__(activities.McadWorkflowActivities)
    observation = {"payload": {"workflow_run_id": "workflow"},
                   "result": {"status": "succeeded", "candidate_revision_id": "revision"}}
    await worker.cad_test_observation(observation)
    await worker.cad_test_observation(observation)
    assert len(observed) == int(initial in {"absent", "blocked", "error"})


def test_receipt_is_bound_to_call_across_replay_and_subsequent_writes(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    first = store.attach_cad_test_result("live-workflow", _score(), return_receipt=True)
    rejected = store.attach_cad_test_result(
        "live-workflow", {"status": "blocked", "reason": "temporary"}, return_receipt=True,
    )
    replay = store.attach_cad_test_result("live-workflow", _score(), return_receipt=True)
    assert first.attempt["applied"] is True
    assert rejected.attempt["applied"] is False
    assert rejected.attempt["evidence"]["status"] == "blocked"
    assert replay.attempt["attempt_id"] == first.attempt["attempt_id"]
    assert replay.replayed is True
    store.attach_cad_test_result("live-workflow", _score(False))
    assert first.canonical["status"] == replay.canonical["status"] == "passed"
    conflict = store.attach_cad_test_result("live-workflow", _score(), return_receipt=True)
    assert conflict.canonical["reason"] == "cad_test_conflicting_scored_results"
    assert conflict.observation["status"] == "blocked"


@pytest.mark.asyncio
async def test_activity_recovers_missing_seal_through_real_observer_and_integration(tmp_path, monkeypatch):
    store = _setup(tmp_path, monkeypatch)
    integration.attach_cad_test_observation(
        {"workflow_run_id": "workflow", "candidate_revision_id": "revision"},
        {"status": "blocked", "reason": "cad_test_sealed_artifact_identity_unavailable",
         "workflow_id": "workflow", "candidate_revision_id": "revision", "case_id": "case"},
        root=tmp_path,
    )
    content = b"downloaded sealed artifact"
    digest = hashlib.sha256(content).hexdigest()
    calls = []

    async def download(key, destination, *, expected_size):
        destination.write_bytes(content)
        return {"sha256": digest, "size_bytes": len(content)}

    def score(**kwargs):
        calls.append(kwargs)
        assert kwargs["artifacts"]["dxf"].read_bytes() == content
        return {**_score(), "artifact_sha256": digest,
                "score": {**_score()["score"], "artifact_sha256": digest}}

    monkeypatch.setattr(cad_test_observer, "download_object", download)
    monkeypatch.setattr(cad_test_observer, "config_from_environment",
                        lambda: CadTestRunnerConfig(root=tmp_path / "scoring"))
    monkeypatch.setattr(integration, "run_cad_test_bundle", score)
    worker = object.__new__(activities.McadWorkflowActivities)
    observation = {"payload": {"workflow_run_id": "workflow"}, "result": {
        "status": "succeeded", "candidate_revision_id": "revision", "worker_build_id": "current",
        "artifacts": [{"artifact_kind": "dxf", "object_key": "sealed-key",
                       "sha256": digest, "size_bytes": len(content)}],
    }}
    await worker.cad_test_observation(observation)
    await worker.cad_test_observation(observation)
    report = json.loads(store.path_for("live-workflow").read_bytes())
    assert report["cad_test"]["status"] == "passed"
    assert [item["evidence"]["status"] for item in report["cad_test_history"]] == ["blocked", "passed"]
    assert len(calls) == 1


def test_cli_fails_closed_when_attachment_returns_no_receipt(tmp_path, monkeypatch, capsys):
    store = _setup(tmp_path, monkeypatch)
    store.attach_cad_test_result("live-workflow", _score())
    config = CadTestRunnerConfig(root=tmp_path / "scoring")
    monkeypatch.setattr(cad_test_live, "resolve_live_cli_config", lambda **kwargs: (config, tmp_path))
    monkeypatch.setattr(cad_test_live, "attach_cad_test_result", lambda *args, **kwargs: "live-workflow")
    assert cad_test_live.main([
        "--artifact", "result.dxf", "--case", "case", "--workflow-id", "workflow",
        "--candidate-revision-id", "revision",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "cad_test_attachment_receipt_missing"


@pytest.mark.parametrize("outcome", ["equivalent", "conflict", "missing"])
def test_attachment_receipt_handles_recheck_outcomes(tmp_path, monkeypatch, outcome):
    store = _setup(tmp_path, monkeypatch)
    artifact = tmp_path / "candidate.dxf"
    artifact.write_bytes(b"sealed artifact")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    store.record_cad_test_seal(
        "live-workflow", candidate_revision_id="revision", worker_build_id="current",
        artifacts={"dxf": {"sha256": digest, "size_bytes": artifact.stat().st_size}},
    )
    result = {**_score(), "artifact_sha256": digest}
    monkeypatch.setattr(integration, "run_cad_test_bundle", lambda **kwargs: result)
    arguments = {"case_id": "case", "root": tmp_path,
                 "config": CadTestRunnerConfig(root=tmp_path / "scoring"), "return_receipt": True}
    payload = {"workflow_run_id": "workflow", "candidate_revision_id": "revision"}
    first = integration.attach_cad_test_result(payload, artifact, **arguments)
    assert first.observation["status"] == "passed"
    if outcome == "equivalent":
        result = {**result, "native_delivery": {"passed": True, "native_solids": 1}}
    elif outcome == "conflict":
        result = {**_score(False), "artifact_sha256": digest}
    else:
        result = None
    latest = integration.attach_cad_test_result(payload, artifact, **arguments)
    assert latest.replayed is False
    assert latest.observation["status"] == {
        "equivalent": "passed", "conflict": "blocked", "missing": "blocked",
    }[outcome]
    assert latest.canonical["status"] == ("blocked" if outcome == "conflict" else "passed")
    assert latest.attempt["applied"] is (outcome == "conflict")
