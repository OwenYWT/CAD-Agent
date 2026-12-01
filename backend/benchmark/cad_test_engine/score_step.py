"""Independent STEP measurement. Offline container entry point."""

import hashlib
import json
import math
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import cadquery as cq

from cq_reference import tests
from reference_contract import (
    ABSOLUTE_VOLUME_TOLERANCE_MM3,
    BOUND_TOLERANCE_MM,
    REFERENCE_CHECK_ID,
    REFERENCE_REQUIREMENT_ID,
    RELATIVE_VOLUME_TOLERANCE,
    load_reference_contract,
)


def _import_snapshot(content):
    with TemporaryDirectory() as temporary:
        snapshot = Path(temporary) / "artifact.step"
        snapshot.write_bytes(content)
        return cq.importers.importStep(str(snapshot))


def _solid_occupancy(model):
    solids = [solid for shape in model.vals() for solid in shape.Solids()]
    if not solids or any(not solid.isValid() or solid.Volume() <= 0 for solid in solids):
        raise ValueError("geometry has no valid positive solids")
    occupancy = solids[0].fuse(*solids[1:]).clean() if len(solids) > 1 else solids[0].clean()
    if not occupancy.isValid() or not math.isfinite(occupancy.Volume()) or occupancy.Volume() <= 0:
        raise ValueError("invalid solid union")
    return occupancy


def _reference_check(model, reference, contract):
    actual = _solid_occupancy(model)
    expected = _solid_occupancy(reference)
    missing = expected.cut(actual)
    excess = actual.cut(expected)
    if not missing.isValid() or not excess.isValid():
        raise ValueError("reference boolean comparison is invalid")
    missing_volume = sum(abs(solid.Volume()) for solid in missing.Solids())
    excess_volume = sum(abs(solid.Volume()) for solid in excess.Solids())
    difference = missing_volume + excess_volume
    tolerance = max(ABSOLUTE_VOLUME_TOLERANCE_MM3, expected.Volume() * RELATIVE_VOLUME_TOLERANCE)
    actual_bounds = actual.BoundingBox()
    expected_bounds = expected.BoundingBox()
    bound_delta = max(abs(getattr(actual_bounds, key) - getattr(expected_bounds, key))
                      for key in ("xmin", "ymin", "zmin", "xmax", "ymax", "zmax"))
    if not all(math.isfinite(value) for value in (difference, tolerance, bound_delta)):
        raise ValueError("nonfinite reference comparison")
    passed = difference <= tolerance and bound_delta <= BOUND_TOLERANCE_MM
    return {
        "id": REFERENCE_CHECK_ID, "requirement_id": REFERENCE_REQUIREMENT_ID,
        "role": "required", "status": "pass" if passed else "fail",
        "message": "Reference solid occupancy matches" if passed else "Reference solid occupancy differs",
        "expected": contract,
        "observed": {
            "reference_volume_mm3": expected.Volume(),
            "symmetric_difference_volume_mm3": difference, "missing_volume_mm3": missing_volume,
            "excess_volume_mm3": excess_volume, "volume_tolerance_mm3": tolerance,
            "max_bound_delta_mm": bound_delta,
        },
    }


def score(step, case):
    artifact_bytes = step.read_bytes()
    contract = load_reference_contract(case)
    if contract["semantic_review_status"] != "approved":
        return {
            "schema_version": "cad-eval-score.v1", "passed": False, "blocked": True,
            "reason": "semantic_review_unavailable", "semantic_review_status": contract["semantic_review_status"],
            "artifact_sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "geometry_valid": False, "requirements_passed": 0, "requirements_total": 0,
            "checks": [], "scorer_error": False,
        }
    reference_bytes = (case / "reference.step").read_bytes()
    check_bytes = (case / "checks.json").read_bytes()
    if (hashlib.sha256(reference_bytes).hexdigest() != contract["reference_sha256"]
            or hashlib.sha256(check_bytes).hexdigest() != contract["checks_sha256"]):
        raise ValueError("reference inputs changed after contract validation")
    model = _import_snapshot(artifact_bytes)
    reference = _import_snapshot(reference_bytes)
    scale = contract["linear_scale_mm_per_source_unit"]
    check_model = model if scale == 1 else cq.Workplane().newObject([shape.scale(1 / scale) for shape in model.vals()])
    check_reference = reference if scale == 1 else cq.Workplane().newObject([shape.scale(1 / scale) for shape in reference.vals()])
    checks = json.loads(check_bytes)
    if (contract["scoring_mode"] == "fixed_reference"
            and not tests(check_reference, checks)["passed"]):
        raise ValueError("independent reference does not satisfy required checks")
    solids = [solid for shape in model.vals() for solid in shape.Solids()]
    validity = bool(solids) and all(solid.isValid() and solid.Volume() > 0 for solid in solids)
    if contract["scoring_mode"] == "invariant_checks":
        required_ids = set(contract["semantic_review"]["required_check_ids"])
        checks = [dict(item, scoring_role="required" if str(item["cadtest_id"]) in required_ids
                       else "diagnostic") for item in checks]
    verdict = tests(check_model, checks)
    rows = list(verdict["checks"])
    if contract["scoring_mode"] == "fixed_reference":
        try:
            rows.append(_reference_check(model, reference, contract))
        except Exception as exc:
            rows.append({
                "id": REFERENCE_CHECK_ID, "requirement_id": REFERENCE_REQUIREMENT_ID,
                "role": "required", "status": "error", "expected": contract,
                "message": type(exc).__name__ + ": " + str(exc),
            })
    else:
        selected = [row for row in rows if str(row["id"]) in set(contract["semantic_review"]["required_check_ids"])]
        rows.append({
            "id": "semantic_invariant_review", "requirement_id": "semantic_invariant_review",
            "role": "required", "status": "pass" if selected and all(row["status"] == "pass" for row in selected) else "fail",
            "expected": contract,
            "observed": {"required_checks": [{"id": row["id"], "status": row["status"]} for row in selected]},
        })
    groups = {}
    for check in rows:
        if check["role"] == "required":
            groups.setdefault(check["requirement_id"] or str(check["id"]), []).append(check["status"] == "pass")
    bounds = cq.Compound.makeCompound(model.vals()).BoundingBox()
    return {
        "schema_version": "cad-eval-score.v1",
        "passed": validity and verdict["passed"] and all(
            row["status"] == "pass" for row in rows if row.get("role") == "required"
        ),
        "artifact_sha256": hashlib.sha256(artifact_bytes).hexdigest(),
        "geometry_valid": validity, "solid_count": len(solids),
        "volume_mm3": sum(solid.Volume() for solid in solids),
        "bbox_mm": [bounds.xlen, bounds.ylen, bounds.zlen],
        "requirements_passed": sum(all(values) for values in groups.values()),
        "requirements_total": len(groups), "checks": rows,
        "scorer_error": any(check["status"] == "error" and check["role"] == "required" for check in rows),
    }


if __name__ == "__main__":
    artifact = Path(sys.argv[1])
    try:
        result = score(artifact, Path(sys.argv[2]))
    except Exception as exc:
        result = {"passed": False, "scorer_error": True, "error": type(exc).__name__ + ": " + str(exc),
                  "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest() if artifact.is_file() else None}
    Path(sys.argv[3]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "scorer_error": result["scorer_error"]}))
    raise SystemExit(1 if result["scorer_error"] else 0)
