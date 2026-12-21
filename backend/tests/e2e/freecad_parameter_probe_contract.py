"""Exercise parameter trials, a protected hook region and local undo with real FreeCAD."""
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys

sys.path.insert(0, "/opt/cad-agent")
import FreeCAD as App
import Part
import Sketcher
import freecad_entry as runner
from freecad_parameter_probe import run_probe
from freecad_state_projector import project_parameters

inputs = Path("/sandbox/input")
outputs = Path("/sandbox/output")
base = inputs / "base.FCStd"


def fixture():
    # The 1 mm allowance belongs to this test design, not a product requirement.
    doc = App.newDocument("Fixture")
    dims = doc.addObject("App::VarSet", "Dims")
    dims.addProperty("App::PropertyLength", "DeskThickness", "Dimensions")
    dims.DeskThickness = 25

    def block(name, x, z, length, height):
        obj = doc.addObject("Part::Box", name)
        obj.Length, obj.Width, obj.Height = length, 18, height
        obj.Placement = App.Placement(App.Vector(x, 0, z), App.Rotation())
        return obj

    spine = block("Spine", 0, 0, 6, 38)
    spine.setExpression("Height", "Dims.DeskThickness + 13 mm")
    bottom = block("Bottom", 6, 0, 34, 6)
    top = block("Top", 6, 32, 34, 6)
    top.setExpression("Placement.Base.z", "Dims.DeskThickness + 7 mm")
    arm = block("Arm", -36, 0, 36, 6)
    lip = block("Lip", -36, 6, 6, 13)
    part = doc.addObject("Part::MultiFuse", "Hanger")
    part.Shapes = [spine, bottom, top, arm, lip]
    doc.recompute()
    doc.saveAs(str(base))
    App.closeDocument(doc.Name)


def change(value, obj="Dims", prop="DeskThickness"):
    return {"object": obj, "property": prop, "value": value,
            "expected_property_type": "App::PropertyLength", "unit": "mm"}


def formal(filename, key, edits, root="Hanger"):
    operations = [{"op_id": f"{key}-{i}", "action": "property.set", "args": args}
                  for i, args in enumerate(edits)]
    operations.append({"op_id": key + "-export", "action": "document.export",
        "args": {"basename": key, "objects": [root], "formats": ["fcstd", "step"]}})
    plan = {"schema_version": "freecad-operation-plan.v1", "document_name": "Fixture", "operations": operations}
    return runner.run_task({"schema_version": "mcad-capability-task.v1", "capability": "freecad",
        "operation": "execute", "inputs": {"base": filename}, "params": {"plan": plan}})["files"]


def inspect(files, thickness):
    doc = App.openDocument(files["fcstd"])
    try:
        doc.recompute()
        param = next(p for p in project_parameters(doc.Dims) if p["property_name"] == "DeskThickness")
        assert param["editable"] and param["value"] == thickness
        assert abs(doc.Top.Shape.distToShape(doc.Bottom.Shape)[0] - thickness - 1) < 1e-6
    finally:
        App.closeDocument(doc.Name)
    shape = Part.read(files["step"])
    assert shape.isValid() and len(shape.Solids) == 1
    # Independent STEP checks of the slot, upper jaw and full protected material.
    slot = Part.makeBox(34, 18, thickness + 1, App.Vector(6, 0, 6))
    assert shape.common(slot).Volume < 1e-6
    assert abs(shape.BoundBox.ZMax - (thickness + 13)) < 1e-6
    return shape.common(Part.makeBox(50, 30, 80, App.Vector(-50, -5, -5)))


fixture()
fingerprint = hashlib.sha256(base.read_bytes()).hexdigest()
task = {"inputs": {"base": base.name}, "params": {"schema_version": "freecad-parameter-probe.v1",
    "fcstd_sha256": fingerprint, "source_hash": "a" * 64, "objects": ["Top", "Bottom"],
    "cases": [[change(25)], [change(32)], [change(-1, "Top", "Height")], [change(29)]]}}
run_probe(task, inputs, outputs, dispatch=runner.DISPATCH, validate=runner._validate_document)
cases = json.loads((outputs / "probe.json").read_text())["cases"]
assert [c["status"] for c in cases] == ["observed", "observed", "failed", "observed"]
assert cases[2]["parameter_id"] == "Top.Height"
gaps = [round(c["minimum_distance_mm"], 6) for c in cases if c["status"] == "observed"]
assert gaps == [26, 33, 30]
assert not App.listDocuments() and hashlib.sha256(base.read_bytes()).hexdigest() == fingerprint
assert not list(outputs.glob("*.FCStd")) and not list(outputs.glob("*.step"))
original = inspect(formal(base.name, "original", []), 25)
accepted = formal(base.name, "thicker", [change(32)])
changed = inspect(accepted, 32)
wrong = inspect(formal(base.name, "drift", [change(32), change(14, "Lip", "Height")]), 32)
shutil.copyfile(accepted["fcstd"], inputs / "thicker.FCStd")
restored = inspect(formal("thicker.FCStd", "restored", [change(25)]), 25)


def difference(shape):
    return original.cut(shape).Volume + shape.cut(original).Volume


assert difference(changed) < 1e-6 and difference(restored) < 1e-6
assert abs(difference(wrong) - 108) < 1e-6
assert hashlib.sha256(base.read_bytes()).hexdigest() == fingerprint
doc = App.newDocument("Coupled")
block = doc.addObject("Part::Box", "Cuboid")
block.Length, block.Width = 60, 40
block.setExpression("Height", "Width - Length + 28 mm")
doc.recompute()
doc.saveAs(str(base))
App.closeDocument(doc.Name)
fingerprint = hashlib.sha256(base.read_bytes()).hexdigest()
edits = [change(88, "Cuboid", "Length"), change(68, "Cuboid", "Width")]
task["params"].update(fcstd_sha256=fingerprint, objects=["Cuboid"],
                      cases=[edits, edits[:1], edits[::-1]])
run_probe(task, inputs, outputs, dispatch=runner.DISPATCH, validate=runner._validate_document)
cases = json.loads((outputs / "probe.json").read_text())["cases"]
assert [c["status"] for c in cases] == ["observed", "failed", "observed"]
for i in (0, 2):
    assert cases[i]["measurements"][0]["bounds_mm"]["max"] == [88, 68, 8]
    files = formal(base.name, f"coupled{i}", task["params"]["cases"][i], "Cuboid")
    doc = App.openDocument(files["fcstd"])
    doc.recompute()
    assert doc.Cuboid.ExpressionEngine and abs(doc.Cuboid.Shape.Volume - 47872) < 1e-6
    assert abs(Part.read(files["step"]).Volume - 47872) < 1e-6
    App.closeDocument(doc.Name)
assert hashlib.sha256(base.read_bytes()).hexdigest() == fingerprint
doc = App.newDocument("NativeTrials")
body = doc.addObject("PartDesign::Body", "Shaft")
profile = body.newObject("Sketcher::SketchObject", "Section")
profile.addGeometry(Part.Circle(App.Vector(0,0,0), App.Vector(0,0,1), 3))
profile.addConstraint(Sketcher.Constraint("Radius", 0, 3.0))
pad = body.newObject("PartDesign::Pad", "Extrusion")
pad.Profile, pad.Length = profile, 12
doc.recompute()
runner.DISPATCH["assembly.instance"](doc, dict(source="Shaft", object="Second", translation_mm=[20,0,0]))
doc.recompute()
doc.saveAs(str(base))
App.closeDocument(doc.Name)
fingerprint = hashlib.sha256(base.read_bytes()).hexdigest()
radius = dict(action="sketch.set_constraint", args=dict(sketch="Section", constraint_index=0,
                                                       expected_type="Radius", value_mm=4))
move = dict(action="assembly.place", args=dict(object="Second", translation_mm=[30,0,0]))
task["params"].update(fcstd_sha256=fingerprint, objects=["Shaft","Second"],
                      cases=[[radius,move], [dict(action="api.execute",args={})],
                             [dict(radius,args=dict(radius["args"],expected_type="Distance"))], [move]])
run_probe(task, inputs, outputs, dispatch=runner.DISPATCH, validate=runner._validate_document)
cases = json.loads((outputs / "probe.json").read_text())["cases"]
assert [c["status"] for c in cases] == ["observed", "failed", "failed", "observed"], cases
distances = [round(c["minimum_distance_mm"],6) for c in cases if c["status"] == "observed"]
assert distances == [22,24], cases
assert all(c['interference_volume_mm3'] == 0 for c in cases if c['status'] == 'observed')
task['params']['cases'] = [[dict(move, args=dict(object='Second', translation_mm=xyz))]
                           for xyz in ([0,0,12], [0,0,10], [0,0,14])]
run_probe(task, inputs, outputs, dispatch=runner.DISPATCH, validate=runner._validate_document)
cases = json.loads((outputs / "probe.json").read_text())["cases"]
assert [round(c["minimum_distance_mm"], 6) for c in cases] == [0,0,2], cases
volumes = [c["interference_volume_mm3"] for c in cases]
assert volumes[0] == volumes[2] == 0 and abs(volumes[1]-math.pi*9*2) < 1e-6, cases
assert not App.listDocuments() and hashlib.sha256(base.read_bytes()).hexdigest() == fingerprint
print("CAD_PARAMETER_PROBE_CONTRACT=" + json.dumps({"trial_gaps_mm": gaps, "native_edits_mm": [25, 32, 25],
    "contact_overlap_separation_mm3": volumes,
    "constraint_and_placement_gaps_mm": distances,
    "original_unchanged": True, "hook_material_difference_mm3": [difference(s) for s in (changed, wrong, restored)]}))
