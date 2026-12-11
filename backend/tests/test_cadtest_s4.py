from copy import deepcopy

import pytest


def contract():
    return {
        "schema_version": "cadtest-s4-contract.v1",
        "case_id": "bracket-case",
        "applicability": "applicable",
    }


def test_s4_contract_is_a_strict_versioned_envelope():
    from cadtest.engineering import validate_contract

    assert validate_contract(contract()) == contract()
    for mutation in (
        {"schema_version": "cadtest-s4-contract.v2"},
        {"applicability": "unknown"},
        {"unexpected": True},
    ):
        invalid = {**contract(), **mutation}
        with pytest.raises(ValueError):
            validate_contract(invalid)


@pytest.mark.parametrize(
    "applicability,expected,reason",
    [
        ("applicable", "not_implemented", "s4_evaluator_not_implemented"),
        ("not_applicable", "not_applicable", "contract_declares_no_engineering_check"),
    ],
)
def test_s4_contract_never_infers_engineering_pass_from_live_attempt(applicability, expected, reason):
    from cadtest.engineering import evaluate_contract

    specification = {**contract(), "applicability": applicability}
    result = evaluate_contract(specification, case_id="bracket-case")

    assert result["stage"] == "S4"
    assert result["status"] == expected
    assert result["reason"] == reason
    assert result["verdict"] is None
    assert result["release_eligible"] is False


def test_s4_contract_case_mismatch_is_undetermined():
    from cadtest.engineering import evaluate_contract

    result = evaluate_contract(contract(), case_id="different-case")

    assert result["status"] == "undetermined"
    assert result["reason"] == "case_contract_mismatch"


def test_s4_stage_contract_is_projected_without_changing_other_stages():
    from cadtest.stages import evaluate_attempt

    case = {
        "id": "bracket-case",
        "description": "Create a bracket",
        "stage_contracts": {"S4": contract()},
    }
    run = {
        "live_evaluation": {"status": "finished", "engineering_acceptance": {"status": "passed"}},
        "engineering_acceptance": {"status": "passed"},
    }

    stages = evaluate_attempt(case, run, dataset_hash="a" * 64)

    assert stages["S4"]["status"] == "not_implemented"
    assert stages["S4"]["reason"] == "s4_evaluator_not_implemented"
    assert stages["S1"]["status"] == "undetermined"
    assert stages["S3"]["status"] == "undetermined"
    assert stages["S5"]["status"] == "not_implemented"
