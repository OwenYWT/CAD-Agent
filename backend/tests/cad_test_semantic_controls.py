"""Real CadQuery scorer controls with simulated approval contracts, not dataset approvals."""

import hashlib
import json
import sys
from pathlib import Path

import cadquery as cq

sys.path.insert(0, "/code")
from score_step import score


def scale_binding_controls(root):
    case = root / "scale-fixture"
    case.mkdir()
    cq.exporters.export(cq.Workplane("XY").box(20, 20, 20), str(case / "reference.step"))
    (case / "prompt.txt").write_text("A solid cube with side length 20 mm.")
    (case / "checks.json").write_text(json.dumps([{
        "cadtest_id": "size", "requirement_id": "size", "requirement_type": "geometry",
        "cadtest_code": "bounds = final_result.val().BoundingBox(); check(all(abs(value - 2) < 1e-6 for value in (bounds.xlen, bounds.ylen, bounds.zlen)) and abs(final_result.val().Volume() - 8) < 1e-6, 'correct cube', 'wrong cube')",
    }]))
    hashes = {name: hashlib.sha256((case / name).read_bytes()).hexdigest()
              for name in ("reference.step", "prompt.txt", "checks.json")}
    metadata = {
        "id": case.name, "linear_scale_mm_per_source_unit": 10,
        "file_hashes": {f"data/cases/{case.name}/{name}": digest for name, digest in hashes.items()},
        "semantic_review": {
            "schema_version": "cad-test-semantic-review.v2", "status": "approved",
            "case_id": case.name, "linear_scale_mm_per_source_unit": 10,
            "review_id": "scale-control", "reviewer": "independent-control-reviewer",
            "reference_sha256": hashes["reference.step"], "prompt_sha256": hashes["prompt.txt"],
            "checks_sha256": hashes["checks.json"], "required_check_ids": ["size"],
            "reviewed_requirement_ids": ["size"],
        },
    }
    for side in (20, 2):
        cq.exporters.export(cq.Workplane("XY").box(side, side, side), str(root / f"cube-{side}.step"))
    records = []
    for mode in ("fixed_reference", "invariant_checks"):
        metadata["semantic_review"]["mode"] = mode
        for scale in (10, 1):
            metadata["linear_scale_mm_per_source_unit"] = scale
            (case / "case.json").write_text(json.dumps(metadata))
            for side in (20, 2):
                result = score(root / f"cube-{side}.step", case)
                records.append({"name": f"{mode}-scale-{scale}-side-{side}",
                                "expected_passed": scale == 10 and side == 20,
                                "expected_blocked": scale == 1, "score": result})
        metadata["linear_scale_mm_per_source_unit"] = 10
        approved_review = dict(metadata["semantic_review"])
        declarations = {
            "explicit-false": {"test_only": False},
            "true": {"test_only": True},
            "null": {"test_only": None},
            "malformed": {"test_only": "false"},
            "reviewer": {"reviewer": "TEST ONLY - GENERATED; NOT HUMAN REVIEWED"},
            "review-note": {"review_note": "Synthetic pipeline test only"},
            "source": {"source": "test-only"},
            "provenance": {"provenance": "NOT HUMAN-REVIEWED"},
        }
        for name, declaration in declarations.items():
            metadata["semantic_review"] = {**approved_review, **declaration}
            (case / "case.json").write_text(json.dumps(metadata))
            records.append({"name": f"{mode}-admission-{name}",
                            "expected_passed": name == "explicit-false",
                            "expected_blocked": name != "explicit-false",
                            "score": score(root / "cube-20.step", case)})
        metadata["semantic_review"] = approved_review
    return records


def main():
    root = Path("/out")
    case = root / "semantic-fixture"
    case.mkdir()
    reference = cq.Workplane("XY").box(40, 30, 8).cut(
        cq.Workplane("XY").box(10, 6, 8).translate((0, 4, 0)))
    cq.exporters.export(reference, str(case / "reference.step"))
    (case / "prompt.txt").write_text("A 40 x 30 x 8 plate with a 10 x 6 through opening offset 4 in Y.")
    (case / "checks.json").write_text(json.dumps([{
        "cadtest_id": 1, "requirement_id": "positive_solid", "requirement_type": "topology",
        "scoring_role": "required", "requirement_description": "A valid solid.",
        "cadtest_code": "check(final_result.val().Volume() > 0, 'positive volume', 'empty')",
    }]))
    files = {name: hashlib.sha256((case / name).read_bytes()).hexdigest()
             for name in ("reference.step", "prompt.txt", "checks.json")}
    (case / "case.json").write_text(json.dumps({
        "id": case.name, "linear_scale_mm_per_source_unit": 1,
        "file_hashes": {f"data/cases/{case.name}/{name}": digest for name, digest in files.items()},
        "semantic_review": {
            "schema_version": "cad-test-semantic-review.v2", "status": "approved",
            "case_id": case.name, "linear_scale_mm_per_source_unit": 1,
            "review_id": "semantic-control-reference", "reviewer": "independent-control-reviewer",
            "mode": "fixed_reference", "reference_sha256": files["reference.step"],
            "prompt_sha256": files["prompt.txt"], "checks_sha256": files["checks.json"],
        },
    }))
    solid = reference.val()
    variants = {
        "reference": (reference, True),
        "reconstructed": (cq.Workplane("XY").rect(40, 30).extrude(8).translate((0, 0, -4)).cut(
            cq.Workplane("XY").center(0, 4).rect(10, 6).extrude(8).translate((0, 0, -4))), True),
        "translated": (reference.translate((1, 0, 0)), False),
        "rotated": (reference.rotate((0, 0, 0), (0, 0, 1), 90), False),
        "same_area_wrong_dimensions": (cq.Workplane("XY").box(40, 30, 8).cut(
            cq.Workplane("XY").box(12, 5, 8).translate((0, 4, 0))), False),
        "wrong_offset": (cq.Workplane("XY").box(40, 30, 8).cut(
            cq.Workplane("XY").box(10, 6, 8)), False),
        "blind_opening": (cq.Workplane("XY").box(40, 30, 8).cut(
            cq.Workplane("XY").box(10, 6, 4).translate((0, 4, 2))), False),
        "missing_opening": (cq.Workplane("XY").box(40, 30, 8), False),
        "extra_opening": (reference.cut(cq.Workplane("XY").box(2, 2, 8).translate((12, 0, 0))), False),
        "extra_body": (cq.Compound.makeCompound([solid, cq.Solid.makeSphere(1, cq.Vector(30, 0, 0))]), False),
        "internal_cavity": (reference.cut(cq.Workplane("XY").box(2, 2, 2).translate((12, 0, 0))), False),
    }
    records = []
    for name, (model, expected) in variants.items():
        path = root / f"{name}.step"
        cq.exporters.export(model, str(path))
        result = score(path, case)
        records.append({"name": name, "expected_passed": expected, "score": result})
    metadata = json.loads((case / "case.json").read_text())
    metadata.pop("semantic_review")
    (case / "case.json").write_text(json.dumps(metadata))
    unreviewed_path = root / "unreviewed.step"
    cq.exporters.export(cq.Solid.makeSphere(10), str(unreviewed_path))
    unreviewed = score(unreviewed_path, case)
    records.append({"name": "unreviewed_reference", "expected_passed": False,
                    "expected_blocked": True, "score": unreviewed})

    checks = [{"cadtest_id": 1, "requirement_id": "positive_solid", "requirement_type": "topology",
               "scoring_role": "diagnostic", "requirement_description": "A valid solid.",
               "cadtest_code": "check(final_result.val().Volume() > 0, 'positive volume', 'empty')"}]
    (case / "checks.json").write_text(json.dumps(checks))
    files = {name: hashlib.sha256((case / name).read_bytes()).hexdigest()
             for name in ("reference.step", "prompt.txt", "checks.json")}
    metadata = json.loads((case / "case.json").read_text())
    metadata["file_hashes"] = {f"data/cases/{case.name}/{name}": digest for name, digest in files.items()}
    metadata["semantic_review"] = {
        "schema_version": "cad-test-semantic-review.v2", "status": "approved",
        "case_id": case.name, "linear_scale_mm_per_source_unit": 1,
        "review_id": "semantic-control-invariants", "reviewer": "independent-control-reviewer",
        "mode": "invariant_checks", "reference_sha256": files["reference.step"],
        "prompt_sha256": files["prompt.txt"], "checks_sha256": files["checks.json"],
        "required_check_ids": [1], "reviewed_requirement_ids": ["positive_solid"],
    }
    (case / "case.json").write_text(json.dumps(metadata))
    invariant_path = root / "invariant_sphere.step"
    cq.exporters.export(cq.Solid.makeSphere(10), str(invariant_path))
    invariant = score(invariant_path, case)
    records.append({"name": "reviewed_invariant_sphere", "expected_passed": True,
                    "score": invariant})
    records.extend(scale_binding_controls(root))
    (root / "semantic-controls.json").write_text(json.dumps(records, indent=2))
    failures = [record["name"] for record in records
                if record["score"].get("passed") is not record["expected_passed"]
                or record["score"].get("scorer_error") is not False
                or (record.get("expected_blocked") and record["score"].get("blocked") is not True)]
    assert not failures, failures
    assert all(any(check["role"] == "required" for check in record["score"]["checks"])
               for record in records if record["score"].get("checks"))
    print("CAD_TEST_SEMANTIC_CONTROLS=" + str(len(records)), flush=True)


if __name__ == "__main__":
    main()
