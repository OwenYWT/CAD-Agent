import json
import runpy
import sys
from pathlib import Path

import FreeCAD as App
import Mesh
import MeshPart
import Part


sys.path.insert(0, "/code")
directory = Path("/out")
controls = {}


def check(name, expected):
    try:
        runpy.run_path("/code/check_native_delivery.py", run_name="__main__")
    except SystemExit as error:
        exit_code = error.code
    result = json.loads((directory / "native-delivery.json").read_text())
    controls[name] = {"expected": expected, "exit_code": exit_code, "result": result}
    (directory / "native-controls.json").write_text(json.dumps(controls, indent=2))
    assert result["passed"] is expected, (name, result)
    assert exit_code == (0 if expected else 1), (name, exit_code)


def prepare(shape, history=False, linear_deflection=0.05, angular_deflection=0.1):
    document = App.newDocument("DeliveryControl")
    if history:
        bodies = []
        for index, part in enumerate((Part.makeBox(10, 20, 15),
                                      Part.makeBox(10, 20, 15, App.Vector(0, 0, 15)))):
            body = document.addObject("PartDesign::Body", "Body" + str(index))
            body.newObject("PartDesign::Feature", "Box" + str(index)).Shape = part
            bodies.append(body)
        feature = document.addObject("Part::Fuse", "Final")
        feature.Base, feature.Tool = bodies
    else:
        feature = document.addObject("PartDesign::Feature", "Final")
        feature.Shape = shape
    document.recompute()
    document.saveAs("/out/result.FCStd")
    Part.export([feature], "/out/result.step")
    mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=linear_deflection,
                                  AngularDeflection=angular_deflection, Relative=False)
    mesh.write("/out/result.stl")
    App.closeDocument(document.Name)
    (directory / "delivery-inputs.json").write_text(json.dumps({
        "fcstd": "result.FCStd", "step": "result.step", "stl": "result.stl",
    }))
    return mesh


box = Part.makeBox(10, 20, 30)
mesh = prepare(box)
check("closed_box", True)
Mesh.Mesh([(App.Vector(0, 0, 0), App.Vector(10, 20, 0), App.Vector(0, 0, 30))]).write("/out/result.stl")
check("single_triangle", False)
mesh.translate(50, 0, 0)
mesh.write("/out/result.stl")
check("shifted_closed_box", False)
distorted = Mesh.Mesh([
    (App.Vector(0, 0, 0), App.Vector(10, 0, 0), App.Vector(0, 20, 0)),
    (App.Vector(0, 0, 0), App.Vector(0, 0, 30), App.Vector(10, 0, 0)),
    (App.Vector(0, 0, 0), App.Vector(0, 20, 0), App.Vector(0, 0, 30)),
    (App.Vector(10, 0, 0), App.Vector(0, 0, 30), App.Vector(0, 20, 0)),
])
distorted.write("/out/result.stl")
check("closed_tetrahedron_same_bounds", False)
prepare(Part.makeCylinder(10, 30))
check("tessellated_cylinder", True)
prepare(Part.makeCylinder(75, 20.923), linear_deflection=0.01)
check("large_cylinder_fine_mesh", True)
prepare(box.cut(Part.makeCylinder(2, 30, App.Vector(5, 10, 0))))
check("box_with_hole", True)
prepare(Part.makeCompound([box, Part.makeBox(5, 5, 5, App.Vector(20, 0, 0))]))
check("two_solid_assembly", True)
prepare(box, history=True)
check("retained_boolean_history", True)
prepare(box)
document = App.openDocument("/out/result.FCStd")
document.getObject("Final").Shape = Part.makeBox(12, 24, 36)
document.recompute()
document.save()
App.closeDocument(document.Name)
check("native_scaled_only", False)
prepare(Part.makeBox(20, 20, 20).cut(Part.makeBox(10, 10, 10, App.Vector(5, 5, 5))))
check("enclosed_cavity", True)
reference_box = Part.makeBox(100, 100, 20)
prepare(reference_box, linear_deflection=0.01)
MeshPart.meshFromShape(
    Shape=reference_box.cut(Part.makeCylinder(2, 10, App.Vector(20, 20, 10))),
    LinearDeflection=0.01, AngularDeflection=0.1, Relative=False,
).write("/out/result.stl")
check("stl_extra_blind_hole", False)
prepare(reference_box, linear_deflection=0.01)
MeshPart.meshFromShape(
    Shape=reference_box.cut(Part.makeBox(4, 4, 10, App.Vector(18, 18, 10))),
    LinearDeflection=0.01, AngularDeflection=0.1, Relative=False,
).write("/out/result.stl")
check("stl_extra_square_recess", False)
print("CAD_TEST_NATIVE_CONTROLS=" + str(len(controls)))
print(json.dumps(controls, indent=2))
