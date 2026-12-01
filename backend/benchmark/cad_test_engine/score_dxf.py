"""Compare planar DXF geometry with the case's independent reference drawing."""

import hashlib
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

import ezdxf


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class UnsupportedDrawing(ValueError):
    pass


def _point(vector, tolerance):
    if not all(math.isfinite(value) for value in vector) or abs(vector.z) > tolerance:
        raise UnsupportedDrawing("expected finite XY-plane geometry")
    return (vector.x, vector.y)


def _primitive(entity, tolerance):
    kind = entity.dxftype()
    if kind == "LINE":
        start = _point(entity.dxf.start, tolerance)
        end = _point(entity.dxf.end, tolerance)
        if start == end:
            raise UnsupportedDrawing("zero-length line")
        return (kind, start, end)
    if kind not in {"CIRCLE", "ARC"}:
        raise UnsupportedDrawing(f"unsupported DXF entity: {kind}")
    center = _point(entity.dxf.center, tolerance)
    radius = entity.dxf.radius
    if not math.isfinite(radius) or radius <= 0:
        raise UnsupportedDrawing("invalid radius")
    if kind == "CIRCLE":
        return (kind, center, radius)
    start, end = entity.dxf.start_angle, entity.dxf.end_angle
    if not math.isfinite(start) or not math.isfinite(end) or (end - start) % 360 == 0:
        raise UnsupportedDrawing("invalid arc span")
    return (kind, center, radius, start % 360, (end - start) % 360)


def _drawing(path, tolerance):
    document = ezdxf.readfile(path)
    if document.units != ezdxf.units.MM:
        raise UnsupportedDrawing("DXF must use millimeters")
    groups = defaultdict(list)
    for entity in document.modelspace():
        kind = entity.dxftype()
        if tuple(entity.dxf.get("extrusion", (0, 0, 1))) != (0, 0, 1) or entity.dxf.get("thickness", 0):
            raise UnsupportedDrawing("expected planar geometry without thickness")
        if kind != "LWPOLYLINE":
            groups[kind].append(_primitive(entity, tolerance))
            continue
        if entity.has_width or not math.isfinite(entity.dxf.elevation) or abs(entity.dxf.elevation) > tolerance:
            raise UnsupportedDrawing("expected a planar polyline without width")
        edges = tuple(_primitive(edge, tolerance) for edge in entity.virtual_entities())
        if not edges:
            raise UnsupportedDrawing("empty polyline")
        for edge in edges:
            groups[edge[0]].append(edge)
    if not groups:
        raise UnsupportedDrawing("empty drawing")
    return groups


def _support_matches(primitive, support, tolerance):
    if primitive[0] == "LINE" and support[0] == "LINE":
        origin, end = support[1:3]
        length = math.dist(origin, end)
        direction = ((end[0] - origin[0]) / length, (end[1] - origin[1]) / length)
        return all(abs((point[0] - origin[0]) * direction[1]
                       - (point[1] - origin[1]) * direction[0]) <= tolerance
                   for point in primitive[1:3])
    return primitive[0] != "LINE" and support[0] != "LINE" and (
        math.dist(primitive[1], support[1]) <= tolerance
        and abs(primitive[2] - support[2]) <= tolerance
    )


def _intervals(primitive, support):
    if primitive[0] == "LINE":
        origin, end = support[1:3]
        length = math.dist(origin, end)
        direction = ((end[0] - origin[0]) / length, (end[1] - origin[1]) / length)
        values = sorted((point[0] - origin[0]) * direction[0]
                        + (point[1] - origin[1]) * direction[1] for point in primitive[1:3])
        return [tuple(values)]
    circumference = 2 * math.pi * support[2]
    if primitive[0] == "CIRCLE":
        return [(0, circumference)]
    start, sweep = (math.radians(value) * support[2] for value in primitive[3:5])
    end = start + sweep
    if end <= circumference:
        return [(start, end)]
    return [(start, circumference), (0, end - circumference)]


def _coverage_matches(actual, reference, tolerance):
    for intervals, other in ((actual, reference), (reference, actual)):
        expanded = sorted((start - tolerance, end + tolerance) for start, end in other)
        for start, end in intervals:
            covered_until = start
            matched = False
            for other_start, other_end in expanded:
                if other_end < covered_until:
                    continue
                if other_start > covered_until:
                    break
                covered_until = max(covered_until, other_end)
                if covered_until >= end:
                    matched = True
                    break
            if not matched:
                return False
    events = []
    for intervals, sign in ((actual, 1), (reference, -1)):
        for start, end in intervals:
            events.extend(((start, sign), (end, -sign)))
    events.sort()
    balance = 0
    index = 0
    while index < len(events):
        boundary = events[index][0]
        while index < len(events) and events[index][0] - boundary <= tolerance:
            balance += events[index][1]
            index += 1
        if balance:
            return False
    return True


def _geometry_matches(actual, reference, tolerance):
    groups = []
    for drawing, side in ((reference, "reference"), (actual, "actual")):
        for primitives in drawing.values():
            for primitive in primitives:
                group = next((item for item in groups
                              if _support_matches(primitive, item["support"], tolerance)), None)
                if group is None:
                    group = {"support": primitive, "reference": [], "actual": []}
                    groups.append(group)
                group[side].extend(_intervals(primitive, group["support"]))
    return all(_coverage_matches(group["actual"], group["reference"], tolerance) for group in groups)


def score(dxf: Path, case: Path) -> dict:
    contract = json.loads((case / "checks.json").read_text(encoding="utf-8"))
    if not isinstance(contract, dict) or set(contract) != {"schema_version", "tolerance_mm"} or (
        contract["schema_version"] != "cad-test-dxf-checks.v1"
    ):
        raise ValueError("unsupported DXF checks contract")
    tolerance = contract["tolerance_mm"]
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("invalid DXF tolerance")
    reference = _drawing(case / "reference.dxf", tolerance)
    expected_counts = Counter({kind: len(entities) for kind, entities in reference.items()})
    problem = None
    try:
        actual = _drawing(dxf, tolerance)
    except UnsupportedDrawing as exc:
        actual = {}
        problem = str(exc)
    actual_counts = Counter({kind: len(entities) for kind, entities in actual.items()})
    matched = problem is None and _geometry_matches(actual, reference, tolerance)
    return {
        "schema_version": "cad-eval-score.v1",
        "passed": matched,
        "geometry_valid": problem is None,
        "requirements_passed": int(matched),
        "requirements_total": 1,
        "checks": [
            {
                "id": "dxf.reference_geometry.v1",
                "status": "pass" if matched else "fail",
                "role": "required",
                "observed": {"entity_counts": actual_counts, "problem": problem},
                "expected": {"entity_counts": expected_counts, "tolerance_mm": tolerance},
            }
        ],
        "scorer_error": False,
        "artifact_sha256": digest(dxf),
    }


def main(artifact: Path, case: Path, output: Path) -> int:
    try:
        result = score(artifact, case)
    except Exception as exc:
        result = {
            "schema_version": "cad-eval-score.v1",
            "passed": False,
            "geometry_valid": False,
            "requirements_passed": 0,
            "requirements_total": 1,
            "checks": [],
            "scorer_error": True,
            "error": f"{type(exc).__name__}: {exc}",
        }
        if artifact.is_file():
            result["artifact_sha256"] = digest(artifact)
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "scorer_error": result["scorer_error"]}))
    return int(result["scorer_error"])


if __name__ == "__main__":
    raise SystemExit(main(*(Path(value) for value in sys.argv[1:])))
