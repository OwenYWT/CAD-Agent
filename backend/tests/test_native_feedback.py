from contextlib import asynccontextmanager
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.exceptions import ApplicationError

from app.freecad.agent_tools import read_tool, tool_schemas
from app.freecad.observations import state_changes
from app.freecad.operation_generator import _feedback_targets
from app.freecad.semantic_state import bounded_agent_context


def plate():
    return {
        "objects": [{"name": "Stock", "type_id": "Part::Box", "is_valid": True,
                     "shape": {"solids": 1, "volume": 1200}, "out": ["Dims"]},
                    {"name": "Dims", "type_id": "App::VarSet", "is_valid": True}],
        "parameters": [{"id": "Dims.L", "object_name": "Dims", "property_name": "L", "value": 60,
                        "unit": "mm", "property_type": "App::PropertyLength", "editable": True}],
    }


def test_agent_sees_released_components_before_reference_geometry_without_expanding_selection():
    state = plate()
    state["objects"][0].update(release_component=True)
    state["objects"].append({"name":"MovingPart", "type_id":"PartDesign::Body", "release_component":True,
        "shape":{"bounds_mm":{"min":[0,0,-50], "max":[24,24,-12.5]}}})
    state["objects"].extend({"name":f"Plane{i}", "type_id":"App::Plane"} for i in range(40))
    context = bounded_agent_context(state)
    assert [f["name"] for f in context["features"] if f["release_component"]] == ["Stock", "MovingPart"]
    assert context["features"][1]["world_bounds_mm"]["max"][2] == -12.5
    assert context["omitted_detail_count"] == 40
    assert [f["name"] for f in bounded_agent_context(state, target_names=["Stock"])["features"]] == ["Stock","Dims"]


def test_adjacent_changes_keep_driver_dependencies_and_failed_measurement_unknown():
    before = plate()
    after = deepcopy(before)
    after["parameters"][0]["value"] = 80
    after["objects"][0]["is_valid"] = False
    after["objects"].append({"name": "Sketch", "type_id": "Sketcher::SketchObject"})
    changes = state_changes(before, after)
    stock, dims, sketch = changes["objects"]
    assert stock["before"]["volume_mm3"] == 1200 and stock["after"] is None
    assert dims["parameters"] == [{"id": "Dims.L", "before": 60, "after": 80,
                                   "unit_before": "mm", "unit_after": "mm"}]
    assert sketch["change"] == "added"
    assert state_changes(after, before)["objects"][0]["change"] == "removed"
    targets = _feedback_targets(after, {"changes": changes})
    assert bounded_agent_context(after, target_names=targets)["features"][0]["dependencies"] == ["Dims"]
    assert before == plate()


def test_diff_is_bounded_and_non_geometric_metadata_does_not_create_an_edit():
    before = plate()
    after = {**before, "revision_id": "test", "selection_context": {"features": []}}
    assert state_changes(before, after)["total_objects"] == 0
    private = deepcopy(after)
    private["objects"].append({"name": "CADAgentLedger", "type_id": "App::FeaturePython"})
    assert state_changes(before, private)["total_objects"] == 0
    after = {"objects": [{"name": f"Box{i}"} for i in range(50)]}
    changes = state_changes({}, after)
    assert changes["omitted_objects"] == 34 and len(changes["objects"]) == 16


def test_description_reports_restrictions_without_granting_authority():
    def describe(action, state):
        return read_tool("freecad_describe_operation", {"action": action}, state=state)
    assert describe("api.execute", None)["execution_tool"] == "freecad_execute_api"
    selected = {"selection_context": {"topology_selector": {"object_name": "Stock"}}}
    assert describe("feature.fillet", selected)["target_validation_required"]
    for action in ("api.execute", "property.set"):
        assert describe(action, selected)["execution_tool"] is None
        assert describe(action, selected)["restriction"]
    assert describe("sketch.patch_relations", {})["execution_tool"] == "freecad_execute"
    repair = read_tool("freecad_describe_operation", {"action": "property.set"}, state={},
                       patch_tool="freecad_patch_cut")
    assert repair["execution_tool"] is None and "freecad_patch_cut" in repair["restriction"]


def test_description_uses_actual_execution_schema_and_selection():
    formats = ("step", "fcstd")
    published = next(t["function"]["parameters"] for t in tool_schemas(has_document=True, required_formats=formats)
                     if t["function"]["name"] == "freecad_execute_api")
    description = read_tool("freecad_describe_operation", {"action": "api.execute"}, state=None,
                            required_formats=formats)
    assert description["parameters"] == published
    assert {"objects", "formats"} <= set(published["required"])
    state = {"selection_context": {"features": [{"kernel_name": "Bore"}]},
             "objects": [{"name": "Bore", "type_id": "PartDesign::Hole"}]}
    for action in ("sketch.create", "feature.pad", "feature.sweep"):
        result = read_tool("freecad_describe_operation", {"action": action}, state=state)
        assert not result["execution_tool"] and result["restriction"]
    state["objects"][0]["type_id"] = "PartDesign::Body"
    assert read_tool("freecad_describe_operation", {"action": "sketch.create"}, state=state)["execution_tool"]


def test_review_projects_only_verified_hole_assignments_before_truncation():
    from app.freecad.observations import review_snapshot
    checks = [dict(check_id=k, kind=k, description=k, hole_group={"group_id": "a"})
              for k in ("hole_count", "hole_diameter")]
    assignment = {"a": [1, 9], "b": [0, 2, 3, 4, 5, 6, 7, 8]}
    evaluation = dict(outcome="passed", feature_count=10, assignment=assignment)
    rows = [dict(check_id=c["check_id"], outcome="passed", measured=values,
                 details={"population_evaluation": evaluation})
            for c, values in zip(checks, [[10], [4, 6, 4, 4, 4, 4, 4, 4, 4, 6]])]
    geometry = {"acceptance_contract": {"checks": checks}, "acceptance": {"evidence": rows}}
    def project():
        return review_snapshot({}, geometry)["checks"]
    assert [c["measured"] for c in project()] == [[2], [6, 6]]
    assert all(c["omitted"] == 0 and c["hole_group_id"] == "a" for c in project())
    assignment["a"] = [1, 1]
    assert all(c["measured"] == [] for c in project())
    assignment["a"] = [1, 9]
    evaluation["outcome"] = "failed"
    assert all(c["measured"] == [] for c in project())


def test_legacy_unbounded_geometry_is_ignored_but_solver_changes_are_visible():
    from app.freecad.reference_geometry import normalize_reference_state
    before = {"schema_version": "freecad-state.v1", "objects": [
        {"name": "Axis", "type_id": "App::Line", "shape": {"bounds_mm": {"max": [0, 10**100, 0]}}},
        {"name": "Profile", "sketch": {"fully_constrained": True, "degrees_of_freedom": 0},
         "inspection": {"constraints": {"items": [{"index": 1, "driving": True}]}}}
    ]}
    after = deepcopy(normalize_reference_state(before))
    assert state_changes(before, after)["objects"] == []
    after["objects"][1]["inspection"]["constraints"]["items"][0]["driving"] = False
    assert state_changes(before, after)["objects"][0]["fields"] == ["solver"]


def test_constraint_edit_history_keeps_both_values_and_excludes_retargeted_constraints():
    before = {"objects": [{"name": "Profile", "type_id": "Sketcher::SketchObject",
              "inspection": {"constraints": {"items": [
                  {"index": 21, "type": "DistanceY", "first": 0, "driving": True, "value": 17.5},
                  {"index": 27, "type": "DistanceY", "first": 8, "driving": True, "value": 12.5}]}}}]}
    after = deepcopy(before)
    rows = after['objects'][0]['inspection']['constraints']['items']
    for row in rows:
        row['value'] += 7
    edits = state_changes(before, after)['objects']
    assert [(r["index"], r["before"], r["after"]) for r in edits[0]["constraint_changes"]] == [
        (21, 17.5, 24.5), (27, 12.5, 19.5)]
    assert bounded_agent_context(dict(after, last_native_edits=edits))['last_native_edits'] == edits
    rows[0]["first"] = 4
    assert not any(row.get('constraint_changes') for row in state_changes(before, after)['objects'])


def test_projector_upgrade_is_not_an_edit_and_does_not_hide_real_changes():
    before = plate()
    after = deepcopy(before)
    after["objects"][0].update(structure={"status": "measured", "category": "other", "members": []},
                               expressions={"total": 0, "items": []})
    before.pop("parameters")
    delta = state_changes(before, after)
    assert delta["objects"] == [] and delta["incomplete_objects"] == 2
    after["objects"][0]["shape"]["volume"] = 1300
    assert state_changes(before, after)["objects"][0]["fields"] == ["shape"]
    assert state_changes(after, before)["objects"][0]["fields"] == ["shape"]


@pytest.mark.asyncio
async def test_replacement_review_uses_verified_head_and_distinguishes_empty_from_missing(monkeypatch):
    from app.workflows import revision_inputs as inputs

    request = SimpleNamespace(tenant_id=uuid4(), project_id=uuid4(), principal_id=uuid4(),
                              expected_base_revision_id=uuid4())
    conn = SimpleNamespace(scalar=AsyncMock(side_effect=[True, False]))

    @asynccontextmanager
    async def transaction(*args):
        yield conn

    monkeypatch.setattr(inputs, "tenant_transaction", transaction)
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(inputs, "committed_artifact_for_revision", lookup)
    assert await inputs.review_base_projection(request) == {}
    assert await inputs.review_base_projection(request) is None
    payload = json.dumps(dict(plate(), schema_version="freecad-state.v2")).encode()
    lookup.return_value = dict(object_key="state", size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(inputs, "get_object", AsyncMock(side_effect=[payload, payload[::-1]]))
    base = await inputs.review_base_projection(request)
    assert lookup.await_args.kwargs["revision_id"] == request.expected_base_revision_id
    changes = state_changes(base, {"objects": [{"name": "Replacement", "type_id": "Part::Box"}]})
    assert {item["object"] for item in changes["objects"] if item["change"] == "removed"} == {"Stock", "Dims"}
    with pytest.raises(ApplicationError, match="integrity"):
        await inputs.review_base_projection(request)


def test_review_is_net_of_checkpoints_and_does_not_upgrade_missing_or_duplicate_evidence():
    from app.freecad.observations import review_snapshot
    final = plate()
    manifest = dict(native_changes=state_changes(final, final), review_changes=state_changes({}, final))
    contract = {"checks": [{"check_id": i, "description": i} for i in ("a", "b", "c")],
                "verification_limits": ["strength"]}
    report = {"acceptance_contract": contract, "acceptance": {"evidence": [
        {"check_id": i, "outcome": "passed", "measured": [3]} for i in ("a", "b", "b")]}}
    review = review_snapshot(manifest, report)
    assert {r["object"] for r in review["objects"]} == {"Stock", "Dims"}
    assert review["unverified"] == ["strength"]
    assert {c["id"]: c["outcome"] for c in review["checks"]} == {
        "a": "passed", "b": "indeterminate", "c": "indeterminate"}
    contract["verification_notices"] = [dict(status="unverified", message="material unknown",
                                             source_refs=[{"source_quote": "strength"}])]
    partial = review_snapshot(dict(manifest, review_changes=None), report)
    assert not partial["comparable"] and partial["unverified"] == ["material unknown"]
    assert partial["checks"] == review["checks"]


def test_gap_guidance_matches_inspection_and_preserves_the_frozen_scope():
    from app.agent.requirements import Inspection
    from app.contracts.acceptance_v2 import PLANAR_GAP_SCOPE
    from app.freecad.operation_generator import _modeling_requirements
    from tests.test_acceptance_comparison_v2 import contract
    scope = {"axis": [0, 0, 1]}
    acceptance = contract({"op": "ge", "unit": "mm", "lower": 5}, scope=scope)
    original = deepcopy(acceptance)
    projected = _modeling_requirements({"acceptance": acceptance}, acceptance["objective"])
    assert PLANAR_GAP_SCOPE in str(Inspection.model_json_schema())
    assert projected["measurement_scope_guidance"] == PLANAR_GAP_SCOPE
    assert projected["acceptance"]["checks"][0]["scope"]["axis"] == scope["axis"]
    assert acceptance == original


def test_repair_keeps_passed_checks_only_from_matching_geometry():
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    workflow = McadAgentWorkflowV2()
    report = {"artifacts": [{"sha256": "file1"}], "acceptance": {"evidence": [
        {"check_id": "width", "outcome": "passed"}, {"check_id": "gap", "outcome": "indeterminate"}]}}
    candidate = {"executed": {"staging_manifest_id": "m", "manifest": {
        "source_hash": "src", "native_changes": state_changes({}, plate()), "outputs": [{"sha256": "file1"}]}},
        "generated": {"source_hash": "src"}, "geometry": {"report": report, "outcome": "passed"}}
    assert workflow._gate_repair_context(candidate)["repair_observation"]["passed_checks"] == ["width"]
    report["artifacts"][0]["sha256"] = "other"
    assert "passed_checks" not in workflow._gate_repair_context(candidate)["repair_observation"]
    candidate["generated"]["source_hash"] = "other"
    assert workflow._gate_repair_context(candidate) == {}
