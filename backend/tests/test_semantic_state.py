from copy import deepcopy
from uuid import uuid4

from app.freecad.semantic_state import bounded_agent_context, project_semantic_state, semantic_delta


def test_feature_identity_dependencies_and_local_parameter_delta():
    doc = uuid4()
    state = {"objects": [{"name": "Sketch", "type_id": "Sketcher::SketchObject", "out": []},
                         {"name": "Pad", "type_id": "PartDesign::Pad", "out": ["Sketch"]}],
             "root_objects": ["Pad"], "parameters": [{"object_name": "Pad", "id": "Pad.Length", "value": 6}]}
    before = project_semantic_state(doc, state)
    changed = deepcopy(state)
    changed["parameters"][0]["value"] = 8
    after = project_semantic_state(doc, changed)
    assert [f["id"] for f in before["features"]] == [f["id"] for f in after["features"]]
    assert after["features"][1]["dependencies"] == [before["features"][0]["id"]]
    delta = semantic_delta(before, after)
    assert len(delta["upserted"]) == 1 and delta["upserted"][0]["kernel_name"] == "Pad"
    assert delta["removed"] == []
    assert after["features"][1]["intent"] is None
    assert project_semantic_state(uuid4(), state)["features"][0]["id"] != before["features"][0]["id"]


def test_agent_context_bounded_without_silently_claiming_completeness():
    state = {"document": "Large", "objects": [{"name": f"Feature{i}", "out": [],
             "properties": {"huge": "x" * 10000}} for i in range(300)], "parameters": []}
    result = bounded_agent_context(state, target_names=["Feature299"])
    assert result["summary"]["object_count"] == 300
    assert result["summary"]["omitted_inventory_count"] == 220
    assert result["features"][0]["name"] == "Feature299"
    assert len(result["features"]) == 1
    assert "huge" not in str(result)


def test_release_faces_and_drivers_do_not_invent_missing_historical_measurements():
    face = {"kind": "face", "geometry_type": "Part::GeomPlane", "center": [0, 0, 1], "normal": [0, 0, 1]}
    driver = {"index": 0, "value": 0, "type": "DistanceY"}
    state = {"objects": [
        {"name": "Body", "release_component": True, "inspection": {
            "topology": {"items": [face, {**face, "area_mm2": 10}], "total_faces": 6}}},
        {"name": "Sketch", "type_id": "Sketcher::SketchObject", "inspection": {"constraints": {
            "items": [{"type": "Radius"}, {**driver, "driving": True}]}}},
        *({"name": f"Other{i}"} for i in range(17)),
    ]}
    body = bounded_agent_context(state)["features"][0]
    assert body["name"] == "Body" and body["unlisted_faces"] == 5
    assert body["native_shape_planes"] == [{"center": [0, 0, 1], "normal": [0, 0, 1], "area_mm2": 10}]
    sketch = bounded_agent_context(state, target_names=["Sketch"])["features"][0]
    assert sketch["driving_constraints"] == [driver] and sketch["unlisted_constraints"] == 1


def test_agent_context_distinguishes_extrusion_from_cumulative_body_bounds():
    props = {"SideType": "Symmetric", "Direction": [0, 1, 0], "Reversed": False}
    state = {"objects": [{"name": "Pad", "type_id": "PartDesign::Pad",
                          "properties": {**props, "Unrelated": "ignore"},
                          "shape": {"bounds_mm": {"min": [0, -50, 0], "max": [20, 50, 10]}}}],
             "parameters": [{"object_name": "Pad", "id": "Pad.Length", "value": 24}]}
    feature = bounded_agent_context(state)["features"][0]
    assert feature["extrusion"] == props
    assert feature["parameters"][0]["value"] == 24
    assert feature["world_bounds_mm"]["max"][1] == 50


def test_native_hierarchy_never_invents_containment_from_dependencies_or_rewrites_history():
    doc, revision = uuid4(), uuid4()
    state = {"objects": [{"name": "Body", "type_id": "PartDesign::Body", "out": ["Pad", "Sketch"]},
                         {"name": "Pad", "type_id": "PartDesign::Pad", "out": ["Sketch"]},
                         {"name": "Sketch", "type_id": "Sketcher::SketchObject", "out": []}]}
    before = project_semantic_state(doc, state, revision_id=revision, previous={"features": []})
    assert before["hierarchy_status"] == "unavailable"
    assert all(f["structure"] is None for f in before["features"])
    measured = deepcopy(state)
    for obj in measured["objects"]:
        obj["structure"] = {"status": "measured", "category": "feature", "members": [], "body_tip": None}
    measured["objects"][0]["structure"].update(category="body", members=["Sketch", "Pad"], body_tip="Pad")
    after = project_semantic_state(doc, measured, revision_id=uuid4(), previous=before)
    assert after["hierarchy_status"] == "measured"
    body, pad, sketch = after["features"]
    assert body["structure"]["member_ids"] == [sketch["id"], pad["id"]]
    assert body["structure"]["body_tip_id"] == pad["id"]
    assert pad["structure"]["container_ids"] == [body["id"]]
    assert pad["dependencies"] == [sketch["id"]]
    assert [f["last_modified"] for f in before["features"]] == [f["last_modified"] for f in after["features"]]


def test_document_lists_drivers_and_keeps_expression_ownership_outside_geometry_digest():
    doc_id = uuid4()
    sketch = dict(name='Profile', type_id='Sketcher::SketchObject')
    before = project_semantic_state(doc_id, {'objects':[sketch]})['features'][0]
    dimension = dict(index=0, name='span', logical_id='a', type='DistanceX', value=40, driving=True)
    sketch.update(inspection={'constraints': {'total':4, 'items':[
        dimension, dict(dimension, index=1, driving=False), dict(dimension, index=2, type='Horizontal'),
        dict(dimension, index=3, name='origin', value=-20)]}},
        expressions={'items':[dict(property='Constraints.origin', expression='-Constraints.span / 2')]})
    after = project_semantic_state(doc_id, {'objects':[sketch]})['features'][0]
    assert after['sketch_dimensions'] == [{k:v for k,v in dimension.items() if k != 'driving'}]
    assert after['expressions'] == sketch['expressions']['items']
    assert before['content_sha256'] == after['content_sha256']
