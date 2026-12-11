import pytest


HASH = "a" * 64
STEP_HASH = "b" * 64
FCSTD_HASH = "c" * 64
STL_HASH = "d" * 64
WORKFLOW = "workflow-s7"
REVISION = "revision-s7"


def contract(**overrides):
    value = {
        "schema_version": "cadtest-s7-contract.v1",
        "case_id": "delivery-case",
        "applicability": "applicable",
        "required_artifact_kinds": ["fcstd", "step", "stl"],
    }
    value.update(overrides)
    return value


def run(**overrides):
    value = {
        "source": {
            "case_id": "delivery-case",
            "dataset_hash": HASH,
            "modeling_path": "extrude_cut",
        },
        "live_evaluation": {"workflow_id": WORKFLOW},
        "workflow_id": WORKFLOW,
        "candidate_revision_id": REVISION,
        "cad_test_seal": {
            "candidate_revision_id": REVISION,
            "artifacts": {
                "fcstd": {"sha256": FCSTD_HASH, "size_bytes": 100},
                "step": {"sha256": STEP_HASH, "size_bytes": 200},
                "stl": {"sha256": STL_HASH, "size_bytes": 300},
            },
        },
    }
    value.update(overrides)
    return value


def test_s7_contract_is_strict_and_explicit():
    from cadtest.delivery import validate_contract

    assert validate_contract(contract()) == contract()
    for mutation in (
        {"schema_version": "cadtest-s7-contract.v2"},
        {"required_artifact_kinds": []},
        {"required_artifact_kinds": ["step", "step"]},
        {"required_artifact_kinds": ["iges"]},
        {"unexpected": True},
    ):
        with pytest.raises(ValueError):
            validate_contract({**contract(), **mutation})


def test_s7_passes_when_required_sealed_inventory_is_complete():
    from cadtest.delivery import evaluate_run

    result = evaluate_run(contract(), run(), dataset_hash=HASH)

    assert result["stage"] == "S7"
    assert result["status"] == "passed"
    assert result["verdict"] is True
    assert result["scope"] == "sealed_artifact_inventory_only"
    assert result["required_artifact_kinds"] == ["fcstd", "step", "stl"]
    assert result["workflow_id"] == WORKFLOW
    assert result["candidate_revision_id"] == REVISION


def test_s7_fails_when_authoritative_inventory_omits_required_artifact():
    from cadtest.delivery import evaluate_run

    candidate = run()
    del candidate["cad_test_seal"]["artifacts"]["stl"]

    result = evaluate_run(contract(), candidate, dataset_hash=HASH)

    assert result["status"] == "failed"
    assert result["verdict"] is False
    assert result["missing_artifact_kinds"] == ["stl"]


@pytest.mark.parametrize(
    "mutation",
    ["missing_seal", "bad_sha", "zero_size", "wrong_case", "wrong_dataset", "wrong_workflow", "wrong_revision"],
)
def test_s7_does_not_pass_unbound_or_malformed_delivery_evidence(mutation):
    from cadtest.delivery import evaluate_run

    candidate = run()
    if mutation == "missing_seal":
        del candidate["cad_test_seal"]
    elif mutation == "bad_sha":
        candidate["cad_test_seal"]["artifacts"]["step"]["sha256"] = "not-a-sha"
    elif mutation == "zero_size":
        candidate["cad_test_seal"]["artifacts"]["step"]["size_bytes"] = 0
    elif mutation == "wrong_case":
        candidate["source"]["case_id"] = "other-case"
    elif mutation == "wrong_dataset":
        candidate["source"]["dataset_hash"] = "e" * 64
    elif mutation == "wrong_workflow":
        candidate["live_evaluation"]["workflow_id"] = "workflow-other"
    elif mutation == "wrong_revision":
        candidate["cad_test_seal"]["candidate_revision_id"] = "revision-other"

    result = evaluate_run(contract(), candidate, dataset_hash=HASH)

    assert result["status"] == "undetermined"
    assert result["verdict"] is None


def test_s7_not_applicable_must_be_explicit():
    from cadtest.delivery import evaluate_run

    specification = contract(
        applicability="not_applicable",
        required_artifact_kinds=[],
    )

    result = evaluate_run(specification, {}, dataset_hash=HASH)

    assert result["status"] == "not_applicable"
    assert result["verdict"] is None


def test_s7_absent_contract_remains_not_implemented():
    from cadtest.stages import evaluate_attempt

    result = evaluate_attempt({"id": "delivery-case"}, {}, dataset_hash=HASH)

    assert result["S7"]["status"] == "not_implemented"


def test_s7_contract_is_projected_for_the_same_attempt():
    from cadtest.stages import evaluate_attempt

    stages = evaluate_attempt(
        {
            "id": "delivery-case",
            "stage_contracts": {"S7": contract()},
        },
        run(),
        dataset_hash=HASH,
    )

    assert stages["S7"]["status"] == "passed"
    assert stages["S6"]["status"] == "not_implemented"


def test_s7_report_exposes_delivery_evidence():
    from benchmark.cad_test_report import render_html

    html = render_html({
        "schema_version": "cad-agent-cadtest-batch-report.v1",
        "manifest": {},
        "cases": [{
            "id": "delivery-case",
            "runs": [{"stage_acceptance": {"S7": {
                "stage": "S7",
                "status": "passed",
                "reason": "sealed_delivery_inventory_complete",
                "artifacts": {"step": {"sha256": STEP_HASH, "size_bytes": 200}},
            }}}],
        }],
    })

    assert "S7 delivery evidence" in html
    assert STEP_HASH in html
