from __future__ import annotations

from copy import deepcopy

import pytest


HASH = "a" * 64
ARTIFACT = "b" * 64
CHECKER = "c" * 64


def contract():
    return {
        "schema_version": "cadtest-s3-contract.v1",
        "case_id": "case-1",
        "applicability": "applicable",
        "components": [
            {"id": "motor", "quantity": 1},
            {"id": "bracket", "quantity": 1},
        ],
        "checks": [
            {"id": "motor-bracket-fit", "kind": "minimum_clearance",
             "component_a": "motor", "component_b": "bracket", "minimum_mm": 0.2},
            {"id": "motor-bracket-collision", "kind": "no_interference",
             "component_a": "motor", "component_b": "bracket", "maximum_overlap_volume_mm3": 0.0},
        ],
    }


def attempt(s3_receipt=None):
    result = {
        "case_id": "case-1",
        "source": {"id": "case-1", "dataset_hash": HASH, "workflow_id": "wf-1"},
        "live_evaluation": {"workflow_id": "wf-1", "status": "finished"},
        "candidate_revision_id": "rev-1",
        "cad_test": {"artifact": {"sha256": ARTIFACT}},
        "cad_test_seal": {"artifacts": {"fcstd": {"sha256": ARTIFACT}}},
    }
    if s3_receipt is not None:
        result["assembly_acceptance"] = s3_receipt
    return result


def receipt(specification, statuses=("pass", "pass")):
    from cadtest.assembly import contract_digest

    return {
        "schema_version": "cadtest-s3-receipt.v1",
        "case_id": "case-1",
        "dataset_hash": HASH,
        "workflow_id": "wf-1",
        "candidate_revision_id": "rev-1",
        "artifact_sha256": ARTIFACT,
        "contract_sha256": contract_digest(specification),
        "checker_sha256": CHECKER,
        "status": "completed",
        "component_inventory": [
            {"id": item["id"], "expected": item["quantity"], "actual": item["quantity"]}
            for item in specification["components"]
        ],
        "checks": [
            {"id": check["id"], "status": status}
            for check, status in zip(specification["checks"], statuses)
        ],
    }


def test_s3_accepts_only_complete_identity_bound_assembly_receipt():
    from cadtest.assembly import evaluate_run

    specification = contract()
    result = evaluate_run(specification, attempt(receipt(specification)), dataset_hash=HASH)

    assert result["status"] == "passed"
    assert result["contract_sha256"] == receipt(specification)["contract_sha256"]
    assert result["artifact_sha256"] == ARTIFACT
    assert result["release_eligible"] is False


@pytest.mark.parametrize("mutation", [
    "case_id", "dataset_hash", "workflow_id", "candidate_revision_id",
    "artifact_sha256", "contract_sha256", "checker_sha256",
])
def test_s3_rejects_receipt_identity_mismatch(mutation):
    from cadtest.assembly import evaluate_run

    specification = contract()
    invalid_receipt = receipt(specification)
    invalid_receipt[mutation] = "wrong"

    result = evaluate_run(specification, attempt(invalid_receipt), dataset_hash=HASH)

    assert result["status"] == "undetermined"


def test_s3_uses_sealed_fcstd_digest_not_step_score_digest():
    from cadtest.assembly import evaluate_run

    specification = contract()
    candidate = attempt(receipt(specification))
    candidate["cad_test"]["artifact"]["sha256"] = "d" * 64

    result = evaluate_run(specification, candidate, dataset_hash=HASH)

    assert result["status"] == "passed"
    assert result["artifact_sha256"] == ARTIFACT


def test_s3_cannot_pass_without_sealed_fcstd_digest():
    from cadtest.assembly import evaluate_run

    specification = contract()
    candidate = attempt(receipt(specification))
    candidate.pop("cad_test_seal")

    result = evaluate_run(specification, candidate, dataset_hash=HASH)

    assert result["status"] == "undetermined"


def test_s3_reports_measured_required_check_failure_as_model_failure():
    from cadtest.assembly import evaluate_run

    specification = contract()
    result = evaluate_run(
        specification,
        attempt(receipt(specification, statuses=("pass", "fail"))),
        dataset_hash=HASH,
    )

    assert result["status"] == "failed"
    assert result["reason"] == "required_assembly_check_failed"


def test_s3_never_passes_when_a_required_check_was_not_checked():
    from cadtest.assembly import evaluate_run

    specification = contract()
    result = evaluate_run(
        specification,
        attempt(receipt(specification, statuses=("pass", "not_checked"))),
        dataset_hash=HASH,
    )

    assert result["status"] == "undetermined"


def test_s3_classifies_measured_component_quantity_mismatch_as_failed():
    from cadtest.assembly import evaluate_run

    specification = contract()
    evidence = receipt(specification)
    evidence["component_inventory"][0]["actual"] = 0

    result = evaluate_run(specification, attempt(evidence), dataset_hash=HASH)

    assert result["status"] == "failed"
    assert result["component_inventory"][0]["status"] == "fail"


def test_s3_marks_only_explicitly_non_applicable_contract_as_not_applicable():
    from cadtest.assembly import evaluate_run

    specification = {
        "schema_version": "cadtest-s3-contract.v1",
        "case_id": "case-1",
        "applicability": "not_applicable",
        "components": [],
        "checks": [],
    }

    result = evaluate_run(specification, attempt(), dataset_hash=HASH)

    assert result["status"] == "not_applicable"


def test_s3_contract_rejects_duplicate_and_unknown_checks():
    from cadtest.assembly import validate_contract

    invalid = deepcopy(contract())
    invalid["checks"].append(deepcopy(invalid["checks"][0]))

    with pytest.raises(ValueError, match="unique"):
        validate_contract(invalid)
    invalid = contract()
    invalid["checks"][0]["kind"] = "model_says_it_fits"
    with pytest.raises(ValueError, match="unsupported"):
        validate_contract(invalid)


def test_s3_step_contract_requires_unique_geometric_component_selectors():
    from cadtest.assembly import validate_contract

    specification = contract()
    specification.update({
        "schema_version": "cadtest-s3-contract.v2",
        "artifact_format": "step",
    })
    specification["components"] = [
        {"id": "motor", "quantity": 1,
         "bounds_mm": {"min": [0, 0, 0], "max": [10, 10, 10]}, "tolerance_mm": 0.01},
        {"id": "bracket", "quantity": 1,
         "bounds_mm": {"min": [0, 0, 10.2], "max": [10, 10, 20]}, "tolerance_mm": 0.01},
    ]

    assert validate_contract(specification)["artifact_format"] == "step"
    specification["components"][1]["bounds_mm"] = deepcopy(specification["components"][0]["bounds_mm"])
    with pytest.raises(ValueError, match="selectors"):
        validate_contract(specification)


def test_s3_step_contract_binds_receipt_to_sealed_step_digest():
    from cadtest.assembly import contract_digest, evaluate_run

    specification = contract()
    specification.update({
        "schema_version": "cadtest-s3-contract.v2",
        "artifact_format": "step",
    })
    specification["components"] = [
        {"id": "motor", "quantity": 1,
         "bounds_mm": {"min": [0, 0, 0], "max": [10, 10, 10]}, "tolerance_mm": 0.01},
        {"id": "bracket", "quantity": 1,
         "bounds_mm": {"min": [0, 0, 10.2], "max": [10, 10, 20]}, "tolerance_mm": 0.01},
    ]
    candidate = attempt()
    candidate["cad_test_seal"]["artifacts"] = {"step": {"sha256": "d" * 64}}
    evidence = receipt(specification)
    evidence.update({"artifact_sha256": "d" * 64,
                     "contract_sha256": contract_digest(specification)})

    result = evaluate_run(specification, {**candidate, "assembly_acceptance": evidence}, dataset_hash=HASH)

    assert result["status"] == "passed"
    assert result["artifact_sha256"] == "d" * 64

def test_live_attempt_projects_s3_from_the_same_artifact_receipt():
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    specification = contract()
    case = {"id": "case-1", "path": "assembly", "stage_contracts": {"S3": specification}}
    result = evaluate_live_attempt(
        case,
        attempt(receipt(specification)),
        dataset_hash=HASH,
    )

    assert result["S3"]["status"] == "passed"
    assert result["S1"]["status"] == "undetermined"
    assert result["S2"]["status"] == "undetermined"


def test_s3_missing_contract_is_undetermined_and_not_a_pass():
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    result = evaluate_live_attempt({"id": "case-1"}, attempt(), dataset_hash=HASH)

    assert result["S3"]["status"] == "undetermined"
    assert result["S3"]["reason"] == "s3_contract_missing"


def test_stage_summary_keeps_not_applicable_separate_from_missing_evidence():
    from cadtest.stages import summarize_attempts

    summary = summarize_attempts([
        {"stage_acceptance": {"S3": {"status": "not_applicable"}}},
        {"stage_acceptance": {"S3": {"status": "unavailable"}}},
    ])

    assert summary["S3"]["not_applicable"] == 1
    assert summary["S3"]["unavailable"] == 1
    assert summary["S3"]["total"] == 2


def test_native_assembly_runner_binds_receipt_to_exact_fcstd_and_checker(monkeypatch, tmp_path):
    import json

    from app.evaluation import cad_test_runner

    artifact_path = tmp_path / "candidate.FCStd"
    artifact_path.write_bytes(b"sealed FCStd bytes")
    specification = contract()
    config = cad_test_runner.CadTestRunnerConfig(
        root=tmp_path / "reports",
        scorer_image="sha256:" + "d" * 64,
        timeout_seconds=15,
    )
    monkeypatch.setattr(
        cad_test_runner.CadTestRunnerConfig,
        "resolved_container_runtime",
        lambda self: "container-runtime",
    )
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if "image" in command:
            return cad_test_runner.subprocess.CompletedProcess(
                command, 0, "sha256:" + "d" * 64, ""
            )
        output = next((config.root / "cad_test").glob("assembly-*"))
        contract_sha = cad_test_runner._sha256(output / "contract.json")
        checks = [{"id": item["id"], "status": "pass"} for item in specification["checks"]]
        (output / "assembly-check.json").write_text(json.dumps({
            "schema_version": "cadtest-s3-receipt.v1",
            "case_id": "case-1", "dataset_hash": HASH, "workflow_id": "wf-1",
            "candidate_revision_id": "rev-1",
            "artifact_sha256": cad_test_runner._sha256(artifact_path),
            "contract_sha256": contract_sha,
            "checker_sha256": cad_test_runner.hashlib.sha256(
                f"{cad_test_runner._sha256(config.resolved_assembly_script())}:{config.scorer_image}".encode("utf-8")
                ).hexdigest(),
                "artifact_name": artifact_path.name,
            "status": "completed", "checks": checks,
        }), encoding="utf-8")
        return cad_test_runner.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(cad_test_runner.subprocess, "run", fake_run)

    result = cad_test_runner.run_native_assembly_check(
        artifact_path=artifact_path,
        case_id="case-1",
        dataset_hash=HASH,
        workflow_id="wf-1",
        candidate_revision_id="rev-1",
        contract=specification,
        config=config,
    )

    assert result["status"] == "completed"
    assert result["artifact_sha256"] == cad_test_runner._sha256(artifact_path)
    assert result["checker_sha256"] == cad_test_runner.hashlib.sha256(
        f"{cad_test_runner._sha256(config.resolved_assembly_script())}:{config.scorer_image}".encode("utf-8")
    ).hexdigest()
    assert commands and commands[0][0] == "container-runtime"
    assert "sha256:" + "d" * 64 in commands[0]


def test_native_assembly_runner_does_not_start_without_fcstd(monkeypatch, tmp_path):
    from app.evaluation import cad_test_runner

    config = cad_test_runner.CadTestRunnerConfig(root=tmp_path)
    monkeypatch.setattr(cad_test_runner.subprocess, "run", lambda *args, **kwargs: pytest.fail("must not run"))

    result = cad_test_runner.run_native_assembly_check(
        artifact_path=tmp_path / "missing.FCStd",
        case_id="case-1",
        dataset_hash=HASH,
        workflow_id="wf-1",
        candidate_revision_id="rev-1",
        contract=contract(),
        config=config,
    )

    assert result["status"] == "unavailable"


def test_native_freecad_checker_measures_positive_clearance_when_runtime_available(tmp_path):
    import shutil
    import subprocess

    from app.evaluation import cad_test_runner

    config = cad_test_runner.CadTestRunnerConfig(root=tmp_path / "reports")
    try:
        runtime = config.resolved_container_runtime()
        image = config.resolved_image()
        available = subprocess.run(
            [runtime, "image", "inspect", image], capture_output=True, timeout=10, check=False
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pytest.skip("configured container runtime is unavailable")
    if shutil.which(runtime) is None or available.returncode != 0:
        pytest.skip("configured CADTest image is unavailable")

    fixture_script = tmp_path / "create-assembly.FCMacro"
    artifact_path = tmp_path / "candidate.FCStd"
    fixture_script.write_text(
        "import FreeCAD as App, Part\n"
        "doc = App.newDocument('S3Control')\n"
        "for name, y in [('motor', 0.0), ('bracket', 10.2)]:\n"
        "    obj = doc.addObject('PartDesign::Feature', name)\n"
        "    obj.Shape = Part.makeBox(10, 10, 10, App.Vector(0, y, 0))\n"
        "    obj.addProperty('App::PropertyString', 'S3ComponentId')\n"
        "    obj.S3ComponentId = name\n"
        "doc.recompute()\n"
        "doc.saveAs('/fixture/candidate.FCStd')\n",
        encoding="utf-8",
    )
    fixture_command = [
        runtime, "run", "--rm", "--network", "none",
        *cad_test_runner._container_bind_mount(tmp_path, "/fixture", readonly=False),
        *cad_test_runner._container_bind_mount(fixture_script, "/create-assembly.FCMacro", readonly=True),
        "--entrypoint", "/opt/freecad/bin/FreeCADCmd", image,
        "--console", "/create-assembly.FCMacro",
    ]
    created = subprocess.run(fixture_command, capture_output=True, timeout=45, check=False)
    if created.returncode != 0 or not artifact_path.is_file():
        pytest.fail(f"FreeCAD fixture generation failed: {created.stderr.decode(errors='replace')[:500]}")

    result = cad_test_runner.run_native_assembly_check(
        artifact_path=artifact_path,
        case_id="case-1",
        dataset_hash=HASH,
        workflow_id="wf-1",
        candidate_revision_id="rev-1",
        contract=contract(),
        config=config,
    )

    assert result["status"] == "completed"
    assert [item["status"] for item in result["checks"]] == ["pass", "pass"]
    assert result["component_inventory"] == [
        {"id": "motor", "expected": 1, "actual": 1},
        {"id": "bracket", "expected": 1, "actual": 1},
    ]

    stricter_contract = contract()
    stricter_contract["checks"][0]["minimum_mm"] = 0.5
    negative = cad_test_runner.run_native_assembly_check(
        artifact_path=artifact_path,
        case_id="case-1",
        dataset_hash=HASH,
        workflow_id="wf-1",
        candidate_revision_id="rev-1",
        contract=stricter_contract,
        config=config,
    )

    assert negative["status"] == "completed"
    assert negative["checks"][0]["status"] == "fail"
