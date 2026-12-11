import pytest


def contract():
    return {
        "schema_version": "cadtest-s5-contract.v1",
        "case_id": "bracket-case",
        "applicability": "applicable",
        "process": "CNC",
    }


def receipt(*, outcome="passed", **overrides):
    report = {
        "schema_version": "durable-dfm-report.v1",
        "outcome": outcome,
        "process": "CNC",
        "material": "aluminum",
        "policy_hash": "a" * 64,
        "metrics": {"minimum_wall_thickness_mm": 2.0},
        "evaluated_rule_ids": ["cnc_min_wall"],
        "unevaluated_rule_ids": [],
        "violations": [],
        "issues": [],
    }
    return {
        "evidence_id": "dfm-evidence-1",
        "evidence_hash": "d" * 64,
        "workflow_run_id": "workflow-123",
        "staging_manifest_id": "manifest-1",
        "revision_id": "revision-1",
        "selected_for_revision": True,
        "gate": "dfm",
        "mode": "advisory",
        "outcome": outcome,
        "report": report,
        **overrides,
    }


def run_with_receipt(receipt_value):
    return {
        "case_id": "bracket-case",
        "candidate_revision_id": "revision-1",
        "source": {"case_id": "bracket-case", "dataset_hash": "b" * 64},
        "live_evaluation": {"workflow_id": "workflow-123"},
        "cad_test": {"identity": {"candidate_revision_id": "revision-1"}},
        "cad_test_seal": {
            "candidate_revision_id": "revision-1",
            "artifacts": {"step": {"sha256": "c" * 64}},
        },
        "dfm_acceptance": receipt_value,
    }


def test_s5_contract_is_strict_and_versioned():
    from cadtest.manufacturing import validate_contract

    assert validate_contract(contract()) == contract()
    for invalid in (
        {**contract(), "schema_version": "cadtest-s5-contract.v2"},
        {**contract(), "process": ""},
        {**contract(), "unexpected": True},
    ):
        with pytest.raises(ValueError):
            validate_contract(invalid)


def test_s5_projects_only_bound_completed_dfm_evidence():
    from cadtest.manufacturing import evaluate_run

    spec = contract()
    result = evaluate_run(spec, run_with_receipt(receipt()), dataset_hash="b" * 64)

    assert result["status"] == "passed"
    assert result["verdict"] is True
    assert result["release_eligible"] is False


@pytest.mark.parametrize(
    "outcome,expected",
    [("failed", "failed"), ("indeterminate", "undetermined")],
)
def test_s5_preserves_dfm_failure_and_incomplete_status(outcome, expected):
    from cadtest.manufacturing import evaluate_run

    spec = contract()
    report = receipt(outcome=outcome)["report"]
    if outcome == "failed":
        report["violations"] = [{
            "rule_id": "cnc_min_wall", "category": "wall_thickness", "severity": "critical",
            "actual_value": 0.2, "message": "wall too thin", "suggestion": "increase thickness",
            "source": "geometric",
        }]
    else:
        report["issues"] = ["analysis incomplete"]
    evidence = receipt(outcome=outcome)
    evidence["report"] = report

    result = evaluate_run(spec, run_with_receipt(evidence), dataset_hash="b" * 64)

    assert result["status"] == expected
    assert result["verdict"] is (False if expected == "failed" else None)


def test_s5_does_not_infer_pass_from_unselected_evidence():
    from cadtest.manufacturing import evaluate_run

    spec = contract()
    run = run_with_receipt(receipt())
    run["dfm_acceptance"]["selected_for_revision"] = False

    result = evaluate_run(spec, run, dataset_hash="b" * 64)

    assert result["status"] == "undetermined"
    assert result["reason"] == "manufacturing_receipt_identity_mismatch"


def test_s5_not_applicable_is_explicit_and_case_mismatch_is_undetermined():
    from cadtest.manufacturing import evaluate_contract

    not_applicable = {**contract(), "applicability": "not_applicable"}
    assert evaluate_contract(not_applicable, case_id="bracket-case")["status"] == "not_applicable"
    assert evaluate_contract(contract(), case_id="another-case")["status"] == "undetermined"


def test_s5_stage_projection_does_not_change_existing_stages():
    from cadtest.stages import evaluate_attempt

    case = {"id": "bracket-case", "description": "Build bracket", "stage_contracts": {"S5": contract()}}
    stages = evaluate_attempt(case, {}, dataset_hash="b" * 64)

    assert stages["S5"]["status"] == "undetermined"
    assert stages["S1"]["status"] == "undetermined"
    assert stages["S2"]["status"] == "undetermined"
    assert stages["S3"]["status"] == "undetermined"
    assert stages["S4"]["status"] == "not_implemented"
    assert stages["S6"]["status"] == "not_implemented"


@pytest.mark.asyncio
async def test_live_attempt_loads_only_dfm_evidence_selected_for_its_revision():
    from uuid import UUID

    from benchmark.live import _attach_s5_dfm_evidence

    workflow_id = "60dddc35-d098-427e-a15b-f2fcd1d43a6a"
    evidence_id = "2d6f4a1c-2074-4a33-84e2-58bd58b8a9f5"
    report = {
        "workflow_id": workflow_id,
        "candidate_revision_id": "revision-current",
        "timeline": [{
            "event_type": "agent.validation_evidence.recorded",
            "payload": {"gate": "dfm", "evidence_id": evidence_id},
        }],
    }
    evidence = {
        "evidence_id": evidence_id,
        "evidence_hash": "a" * 64,
        "workflow_run_id": workflow_id,
        "staging_manifest_id": "manifest-1",
        "revision_id": "revision-current",
        "selected_for_revision": True,
        "gate": "dfm",
        "mode": "advisory",
        "outcome": "passed",
        "report": {"schema_version": "durable-dfm-report.v1", "outcome": "passed"},
    }
    requested = []

    async def load_validation(principal, actual_workflow_id, actual_evidence_id):
        requested.append((actual_workflow_id, actual_evidence_id))
        return evidence

    row = {"candidate_revision_id": "revision-current"}
    await _attach_s5_dfm_evidence(row, report, principal=object(), evidence_loader=load_validation)

    assert requested == [(UUID(workflow_id), UUID(evidence_id))]
    assert row["dfm_acceptance"] == evidence


@pytest.mark.asyncio
async def test_live_attempt_loads_dfm_evidence_from_validation_finished_event():
    from uuid import UUID

    from benchmark.live import _attach_s5_dfm_evidence

    workflow_id = "60dddc35-d098-427e-a15b-f2fcd1d43a6a"
    evidence_id = "2d6f4a1c-2074-4a33-84e2-58bd58b8a9f5"
    report = {
        "workflow_id": workflow_id,
        "candidate_revision_id": "revision-current",
        "timeline": [{
            "event_type": "dfm_validation_finished",
            "payload": {"evidence_id": evidence_id, "outcome": "passed"},
        }],
    }
    evidence = {
        "evidence_id": evidence_id,
        "workflow_run_id": workflow_id,
        "revision_id": "revision-current",
        "selected_for_revision": True,
        "gate": "dfm",
    }
    requested = []

    async def load_validation(principal, actual_workflow_id, actual_evidence_id):
        requested.append((actual_workflow_id, actual_evidence_id))
        return evidence

    row = {"candidate_revision_id": "revision-current"}
    await _attach_s5_dfm_evidence(row, report, principal=object(), evidence_loader=load_validation)

    assert requested == [(UUID(workflow_id), UUID(evidence_id))]
    assert row["dfm_acceptance"] == evidence


@pytest.mark.asyncio
async def test_live_attempt_does_not_attach_unselected_dfm_validation_evidence():
    from benchmark.live import _attach_s5_dfm_evidence

    report = {
        "workflow_id": "60dddc35-d098-427e-a15b-f2fcd1d43a6a",
        "candidate_revision_id": "revision-current",
        "timeline": [{
            "event_type": "agent.validation_evidence.recorded",
            "payload": {"gate": "dfm", "evidence_id": "2d6f4a1c-2074-4a33-84e2-58bd58b8a9f5"},
        }],
    }

    async def load_validation(*_args):
        return {"gate": "dfm", "selected_for_revision": False, "revision_id": None}

    row = {"candidate_revision_id": "revision-current"}
    await _attach_s5_dfm_evidence(row, report, principal=object(), evidence_loader=load_validation)

    assert "dfm_acceptance" not in row
