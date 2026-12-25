"""Read-only parameter exploration in the existing FreeCADCmd capability process."""
from __future__ import annotations

import hashlib
import json
import math

import FreeCAD as App
import Part

from freecad_native_references import NativeReferences
from freecad_state_projector import precise_bounds, project_parameters, world_shape


def _measure(doc, names):
    measurements = []
    shapes = []
    for name in names:
        obj = doc.getObject(name)
        shape = world_shape(obj, getattr(obj, "Shape", None)) if obj is not None else None
        if shape is None or shape.isNull() or not shape.Solids:
            measurements.append({"object": name, "status": "unavailable"})
            continue
        shapes.append(shape)
        box = precise_bounds(shape)
        cylinders = []
        truncated = False
        for face in shape.Faces:
            surface = face.Surface
            if isinstance(surface, Part.Cylinder):
                if len(cylinders) == 8:
                    truncated = True
                    break
                cylinders.append({"axis_point_mm": list(surface.Center), "direction": list(surface.Axis),
                                  "radius_mm": surface.Radius})
        measurements.append({
            "object": name, "status": "measured", "solid_count": len(shape.Solids),
            "volume_mm3": shape.Volume, "bounds_mm": {
                "min": [box.XMin, box.YMin, box.ZMin], "max": [box.XMax, box.YMax, box.ZMax]},
            "cylindrical_faces": cylinders, "cylinders_truncated": truncated,
        })
    result = {"measurements": measurements}
    if len(names) == len(shapes) == 2:
        # Contact and penetration can both have zero separation.
        left, right = shapes
        common = left.common(right)
        if common.isNull() or not common.isValid():
            raise ValueError("Could not establish a valid intersection for this pair")
        result["minimum_distance_mm"] = left.distToShape(right)[0]
        result["interference_volume_mm3"] = sum(abs(s.Volume) for s in common.Solids)
    return result


def check_parameters(doc, edits, *, applied):
    for args in edits:
        obj = doc.getObject(args["object"])
        params = {p["property_name"]: p for p in project_parameters(obj)} if obj is not None else {}
        current = params.get(args["property"])
        if (not current or not current["editable"] or current["unit"] != args.get("unit")
                or current["property_type"] != args["expected_property_type"]
                or type(args["value"]) not in (int, float) or not math.isfinite(args["value"])):
            raise ValueError("Parameter is not an editable numeric property of this document")
        if applied and not math.isclose(current["value"], args["value"], abs_tol=1e-12, rel_tol=1e-12):
            raise ValueError("The recomputed parameter differs from its requested value")


def _dimensions(sketch):
    return hashlib.sha256(json.dumps([
        (c.Type, c.First, c.FirstPos, c.Second, c.SecondPos, c.Value) for c in sketch.Constraints
    ]).encode()).hexdigest()


def sketch_checkpoint(doc, name):
    sketch = doc.getObject(name)
    if sketch is not None and sketch.TypeId == 'Sketcher::SketchObject' and not sketch.FullyConstrained:
        return sketch, _dimensions(sketch), sketch.Geometry


def finish_sketch_edit(ledger, checkpoint):
    # An under-constrained profile can have many solutions at the same dimensions.
    # Reuse its last solution only for the exact inverse of an uninterrupted edit.
    if not checkpoint:
        for key in ('PreviousDimensions', 'PreviousGeometry'):
            if key in ledger.PropertiesList:
                ledger.removeProperty(key)
        return
    sketch, before, geometry = checkpoint
    after = _dimensions(sketch)
    if 'PreviousDimensions' not in ledger.PropertiesList:
        ledger.addProperty('App::PropertyStringList', 'PreviousDimensions', 'CAD Agent')
        ledger.addProperty('Part::PropertyGeometryList', 'PreviousGeometry', 'CAD Agent')
    elif list(ledger.PreviousDimensions) == [sketch.Name, after, before]:
        sketch.Geometry = ledger.PreviousGeometry
    ledger.PreviousDimensions = [sketch.Name, before, after]
    ledger.PreviousGeometry = geometry


def check_native_edits(doc, dimensions, placements):
    for args in dimensions:
        datum = doc.getObject(args['sketch']).getDatum(args['constraint_index'])
        expected = args['value_deg'] if args['expected_type'] == 'Angle' else args['value_mm']
        if not math.isclose(datum.Value, expected, abs_tol=1e-9):
            raise ValueError('Sketch dimension changed during recompute')
    for link, target in placements:
        if not link.Placement.isSame(target, 1e-9):
            raise ValueError('Instance placement changed during recompute')


def run_probe(task, input_root, output_root, *, dispatch, validate):
    params = task["params"]
    cases, names = params["cases"], params["objects"]
    base = input_root / "base.FCStd"
    if (task["inputs"] != {"base": base.name} or base.is_symlink()
            or params["schema_version"] != "freecad-parameter-probe.v1"
            or hashlib.sha256(base.read_bytes()).hexdigest() != params["fcstd_sha256"]
            or not 1 <= len(cases) <= 4 or not 1 <= len(names) <= 4
            or any(not 1 <= len(case) <= 8 for case in cases)):
        raise ValueError("Invalid parameter probe or input identity")
    results = []
    for index, edits in enumerate(cases):
        # A fresh open of the read-only input also discards failed solver state.
        doc = App.openDocument(str(base))
        failed_parameter = None
        try:
            doc.recompute()
            references = NativeReferences(doc, params.get("native_topology"), fcstd_sha256=params["fcstd_sha256"])
            revision = params.get("expected_revision_id", "")
            references.verify_uses(doc, revision)
            properties = [e for e in edits if 'action' not in e]
            check_parameters(doc, properties, applied=False)
            for args in properties:
                failed_parameter = f"{args['object']}.{args['property']}"
                dispatch['property.set'](doc, args)
            if len(edits) > 1:
                failed_parameter = None
            dimensions, placements = [], []
            sketches = {edit['args']['sketch'] for edit in edits if edit.get('action') == 'sketch.set_constraint'}
            checkpoint = sketch_checkpoint(doc, sketches.pop()) if len(sketches) == 1 else None
            action = 'property.set'
            for edit in edits:
                if 'action' not in edit:
                    continue
                action = edit['action']
                if action not in {'sketch.set_constraint', 'assembly.place'}:
                    raise ValueError('Unsupported trial operation')
                args = edit['args']
                dispatch[action](doc, args)
                if action == 'assembly.place':
                    link = doc.getObject(args['object'])
                    placements.append((link, link.Placement))
                else:
                    dimensions.append(args)
            if checkpoint and len(dimensions) == len(edits) and doc.getObject('CADAgentLedger') is not None:
                finish_sketch_edit(doc.CADAgentLedger, checkpoint)
            validate(doc, op_id=f"probe-{index}", action=action)
            references.verify_uses(doc, revision)
            failed_parameter = None
            check_parameters(doc, properties, applied=True)
            check_native_edits(doc, dimensions, placements)
            result = _measure(doc, names)
            json.dumps(result, allow_nan=False)
            results.append({"index": index, "status": "observed", **result})
        except (ValueError, RuntimeError, ArithmeticError, Part.OCCError) as exc:
            results.append({"index": index, "status": "failed", "parameter_id": failed_parameter,
                            "error_code": getattr(exc, "code", "probe_failed"), "message": str(exc)[:500]})
        finally:
            App.closeDocument(doc.Name)
    path = output_root / "probe.json"
    path.write_text(json.dumps({"schema_version": "freecad-probe-result.v1",
        "fcstd_sha256": params["fcstd_sha256"], "source_hash": params["source_hash"],
        "cases": results}, allow_nan=False), encoding="utf-8")
    return {"schema_version": "freecad-operation-result.v1", "status": "succeeded",
            "files": {"probe": str(path)}}
