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
        "bounds_method": "occt-optimal-brep.v1",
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


@pytest.mark.parametrize("axis", list("XYZ"))
def test_bounds_measurements_require_comparable_evidence_and_account_for_roundoff(axis):
    def state(radius):
        return {"bounds_method": "occt-optimal-brep.v1", "objects": [
            {"name": "Round", "type_id": "Part::Feature", "is_valid": True,
             "shape": {"solids": 1, "bounds_mm": {"min": [-radius]*3, "max": [radius]*3}}}
        ]}
    key = "Round." + axis
    base, candidate = state(20), state(22 + 1e-7)
    change = {"expected_linkage": [{"parameter_id": key + suffix, "value": v}
                                    for suffix, v in [("Length", 44), ("Min", -22), ("Max", 22)]]}
    assert [x["status"] for x in modification_checks(base, candidate, change)] == ["passed"]*3
    # A transformed extremum rounds once before the bounding box expands.
    from math import inf, nextafter, ulp
    rotated = state(nextafter(22, inf) + 1e-7)
    assert [x["status"] for x in modification_checks(base, rotated, change)] == ["passed"]*3
    assert [x["status"] for x in modification_checks(base, state(22 + 1.001e-7), change)] == ["failed"]*3
    shifted = state(44 + 1e-7)
    shifted["objects"][0]["shape"]["bounds_mm"]["min"] = [-1e-7 - 3 * ulp(22)] * 3
    expected = {"expected_linkage": [{"parameter_id": key + "Min", "value": 0}]}
    assert modification_checks(base, shifted, expected)[0]["status"] == "passed"
    legacy = state(22)
    del legacy["bounds_method"]
    preserve = {"preserve": [key + "Length"]}
    assert modification_checks(legacy, candidate, preserve)[0]["status"] == "unverified"
    assert modification_checks(legacy, legacy, preserve)[0]["status"] == "unverified"
    assert modification_checks(base, candidate, preserve)[0]["status"] == "failed"

    # The legacy mesh and the candidate agree, but the actual original is smaller.
    original = "a" * 64
    candidate["base_bounds"] = dict(base, fcstd_sha256=original)
    def check_saved(source):
        return modification_checks(legacy, candidate, preserve, base_fcstd_sha256=source)[0]
    assert check_saved(original)["status"] == "failed"
    assert check_saved(original)["before"] == 40
    assert check_saved("b" * 64)["status"] == "unverified"
    assert check_saved(None)["status"] == "unverified"
    # A coarser old mesh should also not reject an unchanged diameter.
    legacy["objects"] = state(24)["objects"]
    candidate["base_bounds"] = dict(state(22), fcstd_sha256=original)
    assert check_saved(original)["status"] == "passed"
    candidate["base_bounds"]["objects"] = []
    assert check_saved(original)["status"] == "unverified"


@pytest.mark.parametrize("axis", list("XYZ"))
def test_linkage_precision_follows_measured_endpoints(axis):
    def located(center, pad):
        return dict(bounds_method="occt-optimal-brep.v1", objects=[dict(
            name="Flange", type_id="Part::Feature", is_valid=True, shape=dict(solids=1, bounds_mm={
                "min": [center - 16 - pad]*3, "max": [center + 16 + pad]*3}))])

    key = "Flange." + axis
    for offset in (0, -0.125, 19.5, -1500, 2000, -10000, 100000):
        measured = located(offset, 1e-7)
        base = located(offset, -1e-7)
        linked = dict(expected_linkage=[dict(parameter_id=key+suffix, value=value)
                                        for suffix, value in (("Length", 32), ("Min", offset-16), ("Max", offset+16))])
        keep = dict(preserve=[key+"Length"])
        assert [r['status'] for r in modification_checks(base, measured, linked)] == ['passed'] * 3
        assert modification_checks(base, measured, keep)[0]['status'] == 'passed'
        different = located(offset, 1.02e-7)
        assert [r['status'] for r in modification_checks(base, different, linked)] == ['failed'] * 3
        assert modification_checks(base, different, keep)[0]['status'] == 'failed'
