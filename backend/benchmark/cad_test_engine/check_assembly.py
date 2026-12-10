"""Run deterministic, read-only S3 assembly checks in FreeCADCmd."""

import hashlib
import json
import math
from pathlib import Path

import FreeCAD as App


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _component_id(obj):
    if "S3ComponentId" in obj.PropertiesList:
        value = str(obj.S3ComponentId).strip()
        if value:
            return value
    return ""


def _shape(obj):
    linked = getattr(obj, "LinkedObject", None)
    target = linked if linked is not None else obj
    shape = getattr(target, "Shape", None)
    if shape is None or shape.isNull() or not shape.isValid():
        return None
    placement = getattr(obj, "Placement", None)
    if linked is not None and placement is not None:
        shape = shape.copy()
        shape.Placement = placement.multiply(getattr(linked, "Placement", App.Placement()))
    return shape


def _step_solids(artifact):
    import Import

    document = App.newDocument("S3StepAssembly")
    Import.insert(artifact, document.Name)
    document.recompute()
    solids = []
    for obj in document.Objects:
        if obj.TypeId == "App::Part" and any(
            (child_shape := _shape(child)) is not None and child_shape.Solids
            for child in obj.OutList
        ):
            continue
        shape = _shape(obj)
        if shape is None:
            continue
        for solid in shape.Solids:
            if not solid.isNull() and solid.isValid() and solid.Volume > 0:
                solids.append(solid.copy())
    return document, solids


def _bounds_match(shape, component):
    box = shape.BoundBox
    actual_min = (box.XMin, box.YMin, box.ZMin)
    actual_max = (box.XMax, box.YMax, box.ZMax)
    expected = component["bounds_mm"]
    tolerance = component["tolerance_mm"]
    return all(abs(actual_min[i] - expected["min"][i]) <= tolerance
               and abs(actual_max[i] - expected["max"][i]) <= tolerance
               for i in range(3))


def _run(artifact, contract_path, output_path, identity):
    contract = json.loads(Path(contract_path).read_text(encoding="utf-8"))
    canonical_contract = json.dumps(
        contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if hashlib.sha256(canonical_contract).hexdigest() != identity.get("contract_sha256"):
        raise ValueError("S3 contract digest does not match runner identity")
    if contract.get("case_id") != identity.get("case_id"):
        raise ValueError("S3 contract case does not match runner identity")
    components = {}
    ambiguous_selectors = set()
    if contract["schema_version"] == "cadtest-s3-contract.v2":
        document, solids = _step_solids(artifact)
        for solid in solids:
            matches = [item["id"] for item in contract["components"]
                       if _bounds_match(solid, item)]
            if len(matches) == 1:
                components.setdefault(matches[0], []).append(solid)
            elif len(matches) > 1:
                ambiguous_selectors.update(matches)
    else:
        document = App.openDocument(artifact)
        document.recompute()
        objects = [obj for obj in document.Objects if _shape(obj) is not None]
        for obj in objects:
            identifier = _component_id(obj)
            if identifier:
                components.setdefault(identifier, []).append(_shape(obj))

    inventory = []
    for expected in contract["components"]:
        actual = components.get(expected["id"], [])
        inventory.append({"id": expected["id"], "expected": expected["quantity"],
                          "actual": len(actual)})

    results = []
    for check in contract["checks"]:
        shapes_a = components.get(check["component_a"], [])
        shapes_b = components.get(check["component_b"], [])
        measurement = None
        if not shapes_a or not shapes_b:
            status = "fail"
            measurement = {"reason": "required_component_missing"}
        else:
            distances = [first.distToShape(second)[0]
                         for first in shapes_a for second in shapes_b]
            overlaps = [first.common(second).Volume
                        for first in shapes_a for second in shapes_b]
            if (check["component_a"] in ambiguous_selectors
                    or check["component_b"] in ambiguous_selectors
                    or any(not math.isfinite(value) for value in distances + overlaps)):
                status = "not_checked"
                measurement = {"reason": "ambiguous_component_selector" if ambiguous_selectors else "non_finite_geometry_measurement"}
            elif check["kind"] == "minimum_clearance":
                measured = min(distances)
                status = "pass" if measured + 1e-7 >= check["minimum_mm"] else "fail"
                measurement = {"minimum_distance_mm": measured,
                               "required_minimum_mm": check["minimum_mm"]}
            else:
                measured = max(overlaps)
                status = "pass" if measured <= check["maximum_overlap_volume_mm3"] + 1e-7 else "fail"
                measurement = {"maximum_overlap_volume_mm3": measured,
                               "allowed_maximum_mm3": check["maximum_overlap_volume_mm3"]}
        results.append({"id": check["id"], "status": status, "measurement": measurement})

    receipt = {
        "schema_version": "cadtest-s3-receipt.v1",
        "policy": "cadtest-s3-step-assembly.v2" if contract["schema_version"] == "cadtest-s3-contract.v2" else "cadtest-s3-virtual-assembly.v1",
        **identity,
        "status": "completed",
        "component_inventory": inventory,
        "checks": results,
    }
    Path(output_path).write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
    App.closeDocument(document.Name)


identity_path = Path("/out/identity.json")
identity = json.loads(identity_path.read_text(encoding="utf-8"))
receipt_path = "/out/assembly-check.json"
try:
    _run(
        "/input/" + identity["artifact_name"],
        "/contract.json",
        receipt_path,
        identity,
    )
except Exception as error:
    Path(receipt_path).write_text(json.dumps({
        "schema_version": "cadtest-s3-receipt.v1",
        **identity,
        "status": "error",
        "reason": "native_assembly_check_error",
        "error": f"{type(error).__name__}: {str(error)[:500]}",
        "checks": [],
    }), encoding="utf-8")
    raise
