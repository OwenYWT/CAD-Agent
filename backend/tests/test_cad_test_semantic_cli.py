"""Permanent real CLI controls for the independently reported semantic defects."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from app.evaluation.session import EvaluationSession
from app.evaluation.store import FileEvaluationStore
from benchmark.cad_test_engine.dataset import load_dataset
from benchmark.cad_test_engine.semantic_review import load_semantic_review


CONTROLS = [
    ("ctb-00002298", "opening_correct_offset", True),
    ("ctb-00002298", "opening_wrong_offset", False),
    ("ctb-00684686", "opening_correct_dimensions", True),
    ("ctb-00684686", "opening_same_area_wrong_dimensions", False),
    ("ctb-00007258", "reference", True),
    ("ctb-00007258", "translate_x", False),
    ("ctb-00037161", "opening_correct", True),
    ("ctb-00037161", "opening_shifted_10mm", False),
]


@pytest.mark.docker
def test_scale_approval_binding_through_real_cad_kernel(tmp_path):
    from app.evaluation.cad_test_runner import CadTestRunnerConfig, _podman_bind_mount

    config = CadTestRunnerConfig(root=tmp_path).pinned()
    tests = Path(__file__).resolve().parent
    completed = subprocess.run([
        "podman", "run", "--rm", "--network", "none", "--memory", "2g", "--cpus", "1",
        *_podman_bind_mount(config.resolved_script().parent, "/code", readonly=True),
        *_podman_bind_mount(tests, "/tests", readonly=True),
        *_podman_bind_mount(tmp_path, "/out", readonly=False),
        "--entrypoint", "python", config.resolved_image(), "/tests/cad_test_semantic_controls.py",
    ], capture_output=True, text=True, encoding="utf-8", timeout=180, check=False)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    records = json.loads((tmp_path / "semantic-controls.json").read_text(encoding="utf-8"))
    results = {record["name"]: record["score"] for record in records}
    for mode in ("fixed_reference", "invariant_checks"):
        assert results[f"{mode}-scale-10-side-20"]["passed"] is True
        assert results[f"{mode}-scale-10-side-2"]["passed"] is False
        for side in (20, 2):
            assert results[f"{mode}-scale-1-side-{side}"]["blocked"] is True
        assert results[f"{mode}-admission-explicit-false"]["passed"] is True
        for declaration in ("true", "null", "malformed", "reviewer", "review-note", "source", "provenance"):
            result = results[f"{mode}-admission-{declaration}"]
            assert result["passed"] is False
            assert result["blocked"] is True
            assert result["reason"] == "semantic_review_unavailable"
            assert result["scorer_error"] is False


@pytest.mark.docker
@pytest.mark.parametrize("case_id,name,expected", CONTROLS)
def test_semantic_controls_through_real_cli_and_native_delivery(tmp_path, case_id, name, expected):
    dataset_root = os.environ.get("CAD_TEST_SEMANTIC_DATASET_ROOT")
    artifact_root = os.environ.get("CAD_TEST_SEMANTIC_ARTIFACT_ROOT")
    if not dataset_root or not artifact_root:
        pytest.skip("set CAD_TEST_SEMANTIC_DATASET_ROOT and CAD_TEST_SEMANTIC_ARTIFACT_ROOT")
    dataset = load_dataset(Path(dataset_root), verify_files=True)
    semantic_review = load_semantic_review(dataset.case_root(case_id))
    reviewed = semantic_review.get("status") == "approved"
    directory = Path(artifact_root) / case_id / name
    artifacts = {kind: directory / f"result.{extension}"
                 for kind, extension in (("step", "step"), ("fcstd", "FCStd"), ("stl", "stl"))}
    assert all(path.is_file() for path in artifacts.values())
    workflow_id, revision_id = uuid4().hex, uuid4().hex
    reports = tmp_path / "reports"
    store = FileEvaluationStore(reports)
    run_id = "live-" + workflow_id
    store.create(EvaluationSession.create(
        mode="observe", evaluation_run_id=run_id, workflow_id=workflow_id,
        source_kind="benchmark", source_id=case_id,
        source_metadata={"modeling_path": "extrude_cut", "expected_worker_build_id": "semantic-control",
                         "dataset_hash": dataset.dataset_hash},
    ))
    store.update_identity(run_id, candidate_revision_id=revision_id)
    store.record_cad_test_seal(
        run_id, candidate_revision_id=revision_id, worker_build_id="semantic-control",
        artifacts={kind: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                          "size_bytes": path.stat().st_size} for kind, path in artifacts.items()},
    )
    command = [sys.executable, "-X", "utf8", "-m", "benchmark.cad_test_live",
               "--artifact", str(artifacts["step"]), "--fcstd", str(artifacts["fcstd"]),
               "--stl", str(artifacts["stl"]), "--case", case_id,
               "--workflow-id", workflow_id, "--candidate-revision-id", revision_id]
    environment = {**os.environ, "CAD_EVALUATION_MODE": "observe",
                   "CAD_EVALUATION_REPORT_ROOT": str(reports),
                   "CAD_TEST_DATASET_ROOT": str(dataset.root),
                   "CAD_TEST_OUTPUT_ROOT": str(tmp_path / "scoring"),
                   "TEMPORAL_WORKER_BUILD_ID": "semantic-control"}
    completed = subprocess.run(command, env=environment, capture_output=True,
                               text=True, encoding="utf-8", timeout=180)
    (tmp_path / "stdout.json").write_text(completed.stdout, encoding="utf-8")
    (tmp_path / "stderr.log").write_text(completed.stderr, encoding="utf-8")
    expected_status = ("passed" if expected else "failed") if reviewed else "blocked"
    assert completed.returncode == (0 if expected_status == "passed" else 1), completed.stdout + completed.stderr
    result = json.loads(completed.stdout)["cad_test"]
    assert result["status"] == expected_status, result
    assert result["model_verdict"] is (expected if reviewed else None)
    assert result["delivery"]["status"] == "passed"
    if reviewed:
        if semantic_review["mode"] == "fixed_reference":
            reference = next(check for check in result["checks"] if check["id"] == "reference_solid_equivalence")
            assert reference["role"] == "required"
            assert reference["status"] == ("pass" if expected else "fail")
        else:
            invariant = next(check for check in result["checks"] if check["id"] == "semantic_invariant_review")
            assert invariant["role"] == "required"
            assert invariant["status"] == ("pass" if expected else "fail")
    else:
        assert result["reason"] == "semantic_review_unavailable"
