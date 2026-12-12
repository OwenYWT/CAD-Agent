"""Independent receiver for the native bracket and vase STEP, STL and G-code."""

import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path

import cadquery as cq
import trimesh

from dfm_validation import evaluate_dfm, _canonical_hash
from feature_verification import measure_checks
from acceptance_comparison import COMPARISON_POLICY_ID

root = Path(sys.argv[1])
rules = json.loads(Path(sys.argv[2]).read_text())
results = {}


def evaluate(shape, kind, expected, unit):
    checks = [
        {
            "check_id": kind,
            "kind": kind,
            "scope": {},
            "comparison": {"op": "eq", "value": expected, "unit": unit},
        }
    ]
    return measure_checks(
        shape,
        checks,
        acceptance_version="engineering-acceptance.v2",
        comparison_policy_id=COMPARISON_POLICY_ID,
    )[0]


with tempfile.TemporaryDirectory() as work:
    policy = {
        "schema_version": "dfm-policy-snapshot.v1",
        "process": "CNC",
        "material": "6061-T6",
        "knowledge_constraints": {"min_end_mill_diameter_mm": 6},
        "threshold_precedence": "configured_rules",
        "rules": [r for r in rules if r["process"] == "CNC"],
    }
    path = Path(work) / "policy.json"
    path.write_text(json.dumps(policy))
    for radius in (2, 4):
        step = root / f"bracket-out/bracket-r{radius}/model.step"
        dfm = evaluate_dfm(step, path, expected_policy_hash=_canonical_hash(policy))
        assert abs(dfm["metrics"]["min_internal_radius_mm"] - radius) < 1e-6, dfm
        assert ("cnc_min_fillet" in [v["rule_id"] for v in dfm["violations"]]) == (
            radius == 2
        ), dfm
        assert "cnc_tool_access" in dfm["unevaluated_rule_ids"]
        assert abs(dfm["metrics"]["min_hole_diameter_mm"] - 3.6) < 1e-6
        results[f"r{radius}"] = dfm
    wall_rule = next(r for r in policy["rules"] if r["id"] == "cnc_wall_thickness")
    wall_rule["threshold_min"] = 4.5
    path.write_text(json.dumps(policy))
    stricter = evaluate_dfm(step, path, expected_policy_hash=_canonical_hash(policy))
    assert stricter["outcome"] == "failed"
    assert [v["rule_id"] for v in stricter["violations"]] == ["cnc_wall_thickness"]
    results["wall_limit_control"] = stricter["violations"][0]
    shape = cq.importers.importStep(str(step)).val()
    checks = [
        evaluate(shape, "base_mount_hole_count", 4, "count"),
        evaluate(shape, "mounting_plate_gauge", 5, "mm"),
    ]
    checks += [
        evaluate(shape, "base_pitch_short", 40, "mm"),
        evaluate(shape, "base_pitch_long", 60, "mm"),
        evaluate(shape, "motor_axis_height", 35, "mm"),
    ]
    assert all(c["outcome"] == "passed" for c in checks), checks
    # Independently read each measured bore's centre from the transferred face.
    from feature_verification import _cylindrical_voids

    holes = [h for h in _cylindrical_voids(shape, 1e-7) if h["complete"]]
    bottom = {
        (round(h["origin"][0], 4), round(h["origin"][1], 4))
        for h in holes
        if abs(h["axis"][2]) > 0.999
    }
    motor = {
        (round(h["origin"][0], 4), round(h["origin"][2], 4))
        for h in holes
        if abs(h["diameter"] - 3.6) < 1e-5
    }
    assert bottom == {(x, y) for x in (-30, 30) for y in (12, 52)}
    assert motor == {(x, z) for x in (-15.5, 15.5) for z in (19.5, 50.5)}
    assert len(holes) == 9 and any(
        abs(h["diameter"] - 22.4) < 1e-6 and abs(h["origin"][2] - 35) < 1e-6
        for h in holes
    )
    edited_shape = cq.importers.importStep(str(root / "bracket-out/bracket-pitch-edit/model.step")).val()
    assert len(edited_shape.Solids()) == 1 and edited_shape.isValid()
    edited_holes = [h for h in _cylindrical_voids(edited_shape, 1e-7) if h["complete"]]
    edited_base = {(round(h["origin"][0], 4), round(h["origin"][1], 4))
                   for h in edited_holes if abs(h["axis"][2]) > 0.999}
    edited_motor = {(round(h["origin"][0], 4), round(h["origin"][2], 4))
                    for h in edited_holes if abs(h["diameter"] - 3.6) < 1e-5}
    gauge = evaluate(edited_shape, "mounting_plate_gauge", 5, "mm")
    assert edited_base == {(x, y) for x in (-27, 27) for y in (12, 52)}
    assert edited_motor == motor and gauge["outcome"] == "passed" and len(edited_holes) == 9
    results["bracket_pitch_edit"] = {"base_centres_mm": sorted(edited_base), "motor_centres_mm": sorted(edited_motor),
                                     "plate_thickness_mm": gauge["measured"]}
    rib_sections = {}
    for z in (15, 36):
        line = cq.Edge.makeLine(cq.Vector(-46, 18, z), cq.Vector(46, 18, z))
        rib_sections[z] = sorted(
            (round(edge.BoundingBox().xmin, 4), round(edge.BoundingBox().xmax, 4))
            for edge in shape.intersect(line).Edges()
        )
    assert rib_sections == {15: [(-40, -36), (36, 40)], 36: []}
    results["bracket_geometry"] = {
        "base_centres": sorted(bottom),
        "motor_centres": sorted(motor),
        "rib_intervals_at_y18_mm": rib_sections,
        "checks": checks,
    }
    for variant in ("original", "edited"):
        folder = root / f"vase-out/vase-{variant}"
        shape = cq.importers.importStep(str(folder / "model.step")).val()
        mesh = trimesh.load_mesh(folder / "model.stl")
        rim = evaluate(shape, "square_mouth_width", 60, "mm")
        seal = evaluate(shape, "sealed_cavity", 1, "count")
        assert rim["outcome"] == seal["outcome"] == "passed", (rim, seal)
        assert (
            abs(shape.BoundingBox().zlen - 160) < 1e-5
            and mesh.is_watertight
            and mesh.is_winding_consistent
        )
        results["vase_" + variant] = {
            "step_volume_mm3": shape.Volume(),
            "front_lobes_at_z55": len(shape.intersect(
                cq.Edge.makeLine(cq.Vector(-35, -35.5, 55), cq.Vector(35, -35.5, 55))
            ).Edges()),
            "stl_triangles": len(mesh.faces),
            "stl_sha256": hashlib.sha256(
                (folder / "model.stl").read_bytes()
            ).hexdigest(),
            "mouth": rim,
            "cavity": seal,
        }
    assert [results["vase_" + v]["front_lobes_at_z55"] for v in ("original", "edited")] == [3, 1]
    # The mesh of a pierced shell is still watertight. Its cavity must fail.
    leak = shape.cut(cq.Solid.makeCylinder(1, 6, cq.Vector(0, 0, -1)))
    perforated = evaluate(leak, "sealed_cavity", 1, "count")
    wrong_width = evaluate(shape, "square_mouth_width", 64, "mm")
    assert perforated["outcome"] == "failed" and wrong_width["outcome"] == "failed", (
        perforated,
        wrong_width,
    )
    results["negative_controls"] = [perforated, wrong_width]
interactive = json.loads((root / "interactive-dfm/analysis.json").read_text())
metrics = interactive["derived_metrics"]
assert (
    abs(
        metrics["min_fillet_radius"]
        - results["r4"]["metrics"]["min_internal_radius_mm"]
    )
    < 1e-6
)
assert (
    abs(
        metrics["max_hole_depth_ratio"]
        - results["r4"]["metrics"]["max_hole_depth_ratio"]
    )
    < 1e-6
)
# This normal chord is independently witnessed by both rib sections above.
assert metrics["min_wall_thickness"] == results["r4"]["metrics"]["min_wall_thickness_mm"] == 4
assert abs(metrics["min_hole_diameter"] - 3.6) < 1e-6
assert (
    sum(
        f["dimensions"]["count"]
        for f in interactive["features"]
        if f["feature_type"] == "hole"
    )
    == 9
)
results["interactive_dfm"] = metrics
for label in ("bracket", "vase"):
    package = root / f"{label}-out/{label}-release/engineering-release.zip"
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "manifest.json",
            *(item["path"] for item in manifest["files"]),
        }
        for item in manifest["files"]:
            contents = archive.read(item["path"])
            assert (
                hashlib.sha256(contents).hexdigest() == item["sha256"]
                and len(contents) == item["size_bytes"]
            )
        if label == "vase":
            job = json.loads(archive.read("slicing-report.json"))
            assert job["source"] == manifest["source"]
            gcode = archive.read("reference-preview.gcode")
            assert hashlib.sha256(gcode).hexdigest() == job["gcode_sha256"]
            # Read the moves independently of PrusaSlicer's per-layer comments.
            levels = set()
            z = 0.0
            previous_e = 0.0
            relative = False
            for raw in gcode.splitlines():
                tokens = raw.split(b";", 1)[0].split()
                if not tokens:
                    continue
                if tokens[0] in (b"M82", b"M83"):
                    relative = tokens[0] == b"M83"
                if tokens[0] not in (b"G0", b"G1", b"G92"):
                    continue
                axes = {
                    word[:1]: float(word[1:])
                    for word in tokens[1:]
                    if word[:1] in (b"X", b"Y", b"Z", b"E")
                }
                z = axes.get(b"Z", z)
                if b"E" in axes:
                    amount = axes[b"E"] if relative else axes[b"E"] - previous_e
                    if (
                        tokens[0] != b"G92"
                        and amount > 0
                        and (b"X" in axes or b"Y" in axes)
                    ):
                        levels.add(z)
                    previous_e = axes[b"E"]
            assert (
                len(levels) == job["layers"] == 800
                and max(levels) == job["last_layer_z_mm"] == 160
            )
            results["gcode"] = {
                "extruding_layers": len(levels),
                "first_z_mm": min(levels),
                "last_z_mm": max(levels),
            }
print("CAD_EXCHANGE=" + json.dumps(results, allow_nan=False), flush=True)
