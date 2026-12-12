import copy
import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.freecad.modification_checks import modification_checks
from app.freecad.release_contracts import ReleaseSubmission
from app.models.native_modification import FreeCADStructuredModificationV1
from benchmark.work_order import Labor, PilotCase, case_report


def test_structured_checks_compare_the_saved_values_and_report_missing_evidence():
    base = {
        "objects": [
            {
                "name": "Plate",
                "is_valid": True,
                "type_id": "Part::Box",
                "shape": {
                    "solids": 1,
                    "bounds_mm": {"min": [0, 0, 0], "max": [80, 30, 5]},
                },
            }
        ],
        "parameters": [
            {
                "id": "Plate.Length",
                "object_name": "Plate",
                "value": 80,
                "unit": "mm",
                "property_type": "App::PropertyLength",
            }
        ],
    }
    final = copy.deepcopy(base)
    final["parameters"][0]["value"] = 100
    final["objects"][0]["shape"]["bounds_mm"]["max"][0] = 100
    request = {
        "parameter_updates": [{"parameter_id": "Plate.Length", "value": 100}],
        "preserve": ["Plate.ZLength"],
        "expected_linkage": [
            {"parameter_id": "Plate.XLength", "value": 99},
            {"parameter_id": "Gone.XMin", "value": 0},
        ],
    }
    assert [c["status"] for c in modification_checks(base, final, request)] == [
        "passed",
        "passed",
        "failed",
        "unverified",
    ]
    final["objects"][0]["type_id"] = "Part::Feature"
    assert {c["status"] for c in modification_checks(base, final, request)} == {
        "unverified"
    }
    with pytest.raises(ValidationError, match="duplicate"):
        FreeCADStructuredModificationV1(
            expected_state_sha256="0" * 64,
            parameter_updates=request["parameter_updates"],
            preserve=["Plate.Length"],
        )


def test_delivery_requires_revision_review_fields_and_listed_drawing():
    revision = uuid4()
    order = {
        "work_order": "A",
        "filename_stem": "A-01",
        "reviewed_revision_id": revision,
        "reviewed_fcstd_sha256": "0" * 64,
        "reviewed_component_names": [],
        "required_formats": ["step"],
        "required_fields": ["material"],
        "fields": {"material": "6061"},
        "source": "specification",
        "review_note": "checked",
    }
    request = {
        "release_name": "A",
        "expected_revision_id": revision,
        "expected_state_version": 1,
        "idempotency_key": "A",
    }
    assert ReleaseSubmission(**request, checklist=order).checklist.fields == {
        "material": "6061"
    }
    lid = {**order, "reviewed_component_names": ["CaseLid"]}
    ReleaseSubmission(**request, checklist=lid, options={"component_names": ["CaseLid"]})
    with pytest.raises(ValidationError, match="复核范围"):
        ReleaseSubmission(**request, checklist=lid, options={"component_names": ["CaseBase"]})
    for change in (
        {"reviewed_component_names": ["CaseLid"]},
        {"fields": {}},
        {"reviewed_revision_id": uuid4()},
        {"required_formats": ["step", "pdf"]},
        {"filename_stem": "../A"},
        {"source": " "},
    ):
        with pytest.raises(ValidationError):
            ReleaseSubmission(**request, checklist={**order, **change})


def test_net_labor_keeps_unknowns_zero_and_negative_savings_distinct():
    values = dict(
        baseline=10,
        baseline_method="manual CAD",
        same_scope_evidence="same delivery",
        operation=4,
        review=2,
        rework=7,
        handoff=1,
        timing_evidence="nonoverlapping timer entries",
    )
    assert Labor(**values).savings() == dict(
        assisted_minutes=14, net_saved_minutes=-4, net_saved_fraction=-0.4
    )
    assert Labor(**{**values, "baseline": 0}).savings()["net_saved_fraction"] is None
    for field in ("baseline", "same_scope_evidence", "timing_evidence", "handoff"):
        assert Labor(**{**values, field: None}).savings()["net_saved_minutes"] is None
    with pytest.raises(ValidationError):
        Labor(operation=float("inf"))


def test_pilot_input_and_live_report_bindings_and_skipped_case(tmp_path: Path):
    import json

    raw = tmp_path / "input"
    raw.write_bytes(b"fixture")
    base = {
        "case_id": "t",
        "origin": "internal_test",
        "task_family": "plate",
        "request_source": "test",
        "input_version": "1",
        "input_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
        "code_commit": "0" * 40,
        "targets": ["length"],
        "preserve": ["height"],
        "expected_linkage": [],
        "deliverables": ["step"],
        "workflow_ids": [],
        "acceptance": "skipped",
        "reason": "missing file reference",
        "labor_minutes": {},
    }
    case = PilotCase(**base)
    out = case_report(case, raw, [])
    assert out["case"]["acceptance"] == "skipped" and out["case"]["payments"] is None
    assert (
        out["labor"]["net_saved_minutes"] is None
        and out["input_workflow_binding"] == "unverified"
    )
    with pytest.raises(ValidationError):
        PilotCase(**{**base, "acceptance": "partial"})
    workflow = uuid4()
    case = PilotCase(**{**base, "workflow_ids": [workflow]})
    report = tmp_path / "eval.json"
    report.write_text(
        json.dumps(
            {
                "schema_version": "cad-live-evaluation-report.v1",
                "workflow_id": str(workflow),
                "timeline": [
                    {
                        "event_type": "session_started",
                        "payload": {"native_import_sha256": "1" * 64},
                    }
                ],
            }
        )
    )
    with pytest.raises(ValueError, match="different original"):
        case_report(case, raw, [report])
    with pytest.raises(ValueError, match="match the work order"):
        case_report(case, raw, [])
    file = tmp_path / "substituted.zip"
    file.write_bytes(b"another delivery")
    with pytest.raises(ValueError, match="delivery receipt"):
        case_report(
            PilotCase(**{**base, "release_id": uuid4(), "release_sha256": "0" * 64}),
            raw,
            [],
            file,
        )
