import pytest


HASH = "a" * 64
ARTIFACT = "b" * 64
WORKFLOW = "workflow-1"
REVISION = "revision-1"


def contract(**overrides):
    value = {
        "schema_version": "cadtest-s6-contract.v1",
        "case_id": "drawing-case",
        "applicability": "applicable",
        "drawing_scope": "planar_2d",
        "artifact_format": "dxf",
        "units": "mm",
        "required_check_ids": ["dxf.reference_geometry.v1"],
    }
    value.update(overrides)
    return value


def run(*, status="passed", check_status="pass", **overrides):
    value = {
        "source": {
            "case_id": "drawing-case",
            "dataset_hash": HASH,
            "modeling_path": "2d",
        },
        "live_evaluation": {"workflow_id": WORKFLOW},
        "candidate_revision_id": REVISION,
        "cad_test": {
            "schema_version": "cad-test-evidence.v1",
            "authority": "independent_cad_scorer",
            "status": status,
            "verdict": status == "passed",
            "model_verdict": status == "passed",
            "case": {
                "id": "drawing-case",
                "dataset_hash": HASH,
                "scorer_image": "sha256:" + "d" * 64,
            },
            "identity": {
                "workflow_id": WORKFLOW,
                "candidate_revision_id": REVISION,
                "artifact_sha256": ARTIFACT,
                "case_match": True,
                "dataset_match": True,
                "workflow_match": True,
                "candidate_revision_match": True,
                "artifact_match": True,
            },
            "artifact": {"sha256": ARTIFACT},
            "checks": [{
                "id": "dxf.reference_geometry.v1",
                "role": "required",
                "status": check_status,
            }],
        },
        "cad_test_seal": {
            "candidate_revision_id": REVISION,
            "artifacts": {"dxf": {"sha256": ARTIFACT}},
        },
    }
    value.update(overrides)
    return value


def test_s6_contract_is_strict_and_versioned():
    from cadtest.drawing import validate_contract

    assert validate_contract(contract()) == contract()
    for mutation in (
        {"schema_version": "cadtest-s6-contract.v2"},
        {"artifact_format": "pdf"},
        {"units": "inch"},
        {"required_check_ids": []},
        {"required_check_ids": ["unknown.check.v1"]},
        {"unexpected": True},
    ):
        with pytest.raises(ValueError):
            validate_contract({**contract(), **mutation})


def test_s6_accepts_bound_dxf_geometry_receipt():
    from cadtest.drawing import evaluate_run

    result = evaluate_run(contract(), run(), dataset_hash=HASH)

    assert result["stage"] == "S6"
    assert result["status"] == "passed"
    assert result["verdict"] is True
    assert result["artifact_sha256"] == ARTIFACT
    assert result["units"] == "mm"


def test_s6_preserves_trusted_geometry_failure():
    from cadtest.drawing import evaluate_run

    result = evaluate_run(
        contract(), run(status="failed", check_status="fail"), dataset_hash=HASH
    )

    assert result["status"] == "failed"
    assert result["verdict"] is False


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("missing_artifact", "drawing_artifact_missing"),
        ("missing_score", "drawing_score_missing"),
        ("wrong_revision", "drawing_identity_mismatch"),
        ("wrong_artifact", "drawing_artifact_identity_mismatch"),
        ("wrong_workflow", "drawing_identity_mismatch"),
        ("missing_check", "drawing_required_check_missing"),
    ],
)
def test_s6_does_not_infer_verdict_from_incomplete_or_unbound_evidence(mutation, reason):
    from cadtest.drawing import evaluate_run

    candidate = run()
    if mutation == "missing_artifact":
        del candidate["cad_test_seal"]["artifacts"]["dxf"]
    elif mutation == "missing_score":
        del candidate["cad_test"]
    elif mutation == "wrong_revision":
        candidate["cad_test_seal"]["candidate_revision_id"] = "revision-other"
    elif mutation == "wrong_artifact":
        candidate["cad_test"]["artifact"]["sha256"] = "c" * 64
    elif mutation == "wrong_workflow":
        candidate["cad_test"]["identity"]["workflow_id"] = "workflow-other"
    elif mutation == "missing_check":
        candidate["cad_test"]["checks"] = []

    result = evaluate_run(contract(), candidate, dataset_hash=HASH)

    assert result["status"] == "undetermined"
    assert result["verdict"] is None
    assert result["reason"] == reason


@pytest.mark.parametrize("mutation", ["missing_scorer", "wrong_path"])
def test_s6_requires_authoritative_2d_scorer_evidence(mutation):
    from cadtest.drawing import evaluate_run

    candidate = run()
    if mutation == "missing_scorer":
        del candidate["cad_test"]["case"]["scorer_image"]
    else:
        candidate["source"]["modeling_path"] = "extrude_cut"

    result = evaluate_run(contract(), candidate, dataset_hash=HASH)

    assert result["status"] == "undetermined"
    assert result["reason"] == (
        "drawing_scorer_identity_missing" if mutation == "missing_scorer"
        else "drawing_scope_mismatch"
    )


def test_s6_not_applicable_is_explicit():
    from cadtest.drawing import evaluate_contract

    specification = {**contract(), "applicability": "not_applicable", "required_check_ids": []}
    assert evaluate_contract(specification, case_id="drawing-case")["status"] == "not_applicable"

    result = evaluate_contract(
        {**contract(), "applicability": "not_applicable", "required_check_ids": []},
        case_id="drawing-case",
    )

    assert result["status"] == "not_applicable"
    assert result["verdict"] is None


def test_s6_case_without_contract_remains_not_implemented():
    from cadtest.stages import evaluate_attempt

    stages = evaluate_attempt(
        {"id": "drawing-case", "description": "Draw it"},
        {},
        dataset_hash=HASH,
    )

    assert stages["S6"]["status"] == "not_implemented"


def test_s6_contract_is_projected_from_same_attempt():
    from cadtest.stages import evaluate_attempt

    stages = evaluate_attempt(
        {"id": "drawing-case", "description": "Draw it", "stage_contracts": {"S6": contract()}},
        run(),
        dataset_hash=HASH,
    )

    assert stages["S6"]["status"] == "passed"
    assert stages["S7"]["status"] == "not_implemented"


def test_s6_rejects_conflicting_model_verdict():
    from cadtest.drawing import evaluate_run

    candidate = run()
    candidate["cad_test"]["model_verdict"] = False

    result = evaluate_run(contract(), candidate, dataset_hash=HASH)

    assert result["status"] == "undetermined"
    assert result["reason"] == "drawing_verdict_conflict"


def test_s6_report_html_includes_drawing_evidence():
    from benchmark.cad_test_report import render_html

    html = render_html({
        "schema_version": "cad-agent-cadtest-batch-report.v1",
        "manifest": {},
        "cases": [{
            "id": "drawing-case",
            "runs": [{"stage_acceptance": {"S6": {
                "stage": "S6",
                "status": "passed",
                "reason": "bound_dxf_drawing_evaluated",
                "artifact_sha256": ARTIFACT,
            }}}],
        }],
    })

    assert "S6 drawing evidence" in html
    assert ARTIFACT in html
