"""Create a native fixture or independently reopen the delivered customer files."""

import hashlib
import json
import math
import os
from pathlib import Path
import zipfile

import FreeCAD as App
import Part

root = Path("/pilot")


def measure(shape, length):
    assert len(shape.Solids) == 1 and shape.isValid() and not shape.check(True)
    bounds = shape.BoundBox
    actual = [bounds.XMin, bounds.XLength, bounds.YLength, bounds.ZLength]
    assert all(
        math.isclose(a, b, abs_tol=1e-6) for a, b in zip(actual, [0, length, 30, 5])
    ), actual
    axes = sorted(
        (face.Surface.Center.x, face.Surface.Center.y, face.Surface.Radius)
        for face in shape.Faces
        if face.Surface.TypeId == "Part::GeomCylinder"
    )
    expected = [(10, 15, 3), (length - 10, 15, 3)]
    assert len(axes) == 2 and all(
        math.dist(a, b) < 1e-6 for a, b in zip(axes, expected)
    ), axes
    assert abs(shape.Volume - (length * 30 - 2 * math.pi * 3**2) * 5) < 1e-4
    return {
        "length_mm": bounds.XLength,
        "pitch_mm": axes[1][0] - axes[0][0],
        "diameter_mm": axes[0][2] * 2,
        "thickness_mm": bounds.ZLength,
        "left_inset_mm": axes[0][0] - bounds.XMin,
        "right_inset_mm": bounds.XMax - axes[1][0],
    }


if os.getenv("PILOT_VERIFY"):
    with zipfile.ZipFile(root / "delivery.zip") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        for row in manifest["files"]:
            data = archive.read(row["path"])
            assert (
                len(data) == row["size_bytes"]
                and hashlib.sha256(data).hexdigest() == row["sha256"]
            )
        for name in ("Pilot-100.FCStd", "Pilot-100.step"):
            (root / name).write_bytes(archive.read(name))
    native = App.openDocument(str(root / "Pilot-100.FCStd"))
    before = measure(native.Result.Shape, 100)
    exchange = measure(Part.read(str(root / "Pilot-100.step")), 100)
    assert (
        native.Result.Base == native.FirstCut and native.Result.Tool == native.RightHole
    )
    assert native.RightHole.ExpressionEngine and native.FirstCut.Base == native.Plate
    native.Plate.Length = 110
    native.recompute()
    native.saveAs(str(root / "reedit.FCStd"))
    App.closeDocument(native.Name)
    reopened = App.openDocument(str(root / "reedit.FCStd"))
    print(
        "PILOT_ROUNDTRIP="
        + json.dumps(
            {
                "native": before,
                "step": exchange,
                "reedit": measure(reopened.Result.Shape, 110),
            }
        ),
        flush=True,
    )
else:
    d = App.newDocument("WorkOrderPlate")
    plate = d.addObject("Part::Box", "Plate")
    plate.Length, plate.Width, plate.Height = 80, 30, 5
    first = d.addObject("Part::Cylinder", "LeftHole")
    second = d.addObject("Part::Cylinder", "RightHole")
    for obj, x in ((first, 10), (second, 70)):
        obj.Radius, obj.Height = 3, 5
        obj.Placement.Base = App.Vector(x, 15, 0)
    second.setExpression("Placement.Base.x", "Plate.Length - 10 mm")
    cut = d.addObject("Part::Cut", "FirstCut")
    cut.Base, cut.Tool = plate, first
    part = d.addObject("Part::Cut", "Result")
    part.Base, part.Tool = cut, second
    d.recompute()
    evidence = measure(part.Shape, 80)
    d.saveAs(str(root / "pilot.FCStd"))
    part.Shape.exportStep(str(root / "pilot.step"))
    print("PILOT_SOURCE=" + json.dumps(evidence), flush=True)
