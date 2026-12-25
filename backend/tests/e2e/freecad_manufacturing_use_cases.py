"""Run in FreeCADCmd with the packaged runner and backend/tests mounted at /tests."""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, "/opt/cad-agent")
import FreeCAD as App
import Part
import freecad_entry as runner
from freecad_engineering import EngineeringError, run_engineering
from freecad_release import run_release

root = Path(os.environ.get("CAD_USECASE_OUTPUT") or tempfile.mkdtemp())
fixtures = Path("/tests/fixtures/native_use_cases")
runner.INPUT_ROOT = root / "input"
runner.INPUT_ROOT.mkdir(exist_ok=True)
revision = "22a3602b-bb2f-4b82-a839-86c5cb8831d7"


def execute(label, operations, base=None):
    runner.OUTPUT_ROOT = root / label
    runner.OUTPUT_ROOT.mkdir(exist_ok=True)
    task = {
        "schema_version": "mcad-capability-task.v1",
        "capability": "freecad",
        "operation": "execute",
        "inputs": {"base": base} if base else {},
        "params": {
            "plan": {
                "schema_version": "freecad-operation-plan.v1",
                "document_name": "Model",
                "operations": operations,
            }
        },
    }
    return runner.run_task(task)["files"]


def generate(label, macro, names, prefix=""):
    source = prefix + (fixtures / macro).read_text()
    return execute(
        label,
        [
            {
                "op_id": "build",
                "action": "api.execute",
                "args": {
                    "source": source,
                    "environment": "headless",
                    "modules": ["Part"],
                },
            },
            {
                "op_id": "export",
                "action": "document.export",
                "args": {
                    "objects": names,
                    "formats": ["fcstd", "step", "stl"],
                    "basename": "model",
                },
            },
        ],
    )


def measure(base, mode, first, second, travel=None):
    output = root / (first + "-" + second + "-" + mode)
    output.mkdir(exist_ok=True)
    params = {
        "kind": "native_measure",
        "component_name": first,
        "other_component_name": second,
        "measurement": mode,
        "expected_revision_id": revision,
        "selectors": [],
    }
    if travel is not None:
        params["travel_mm"] = travel
    result = run_engineering(
        {"params": params, "inputs": {"base": base}}, runner.INPUT_ROOT, output
    )
    report = json.loads(Path(result["files"]["engineering_report"]).read_text())
    assert (
        report["source_fcstd_sha256"]
        == hashlib.sha256((runner.INPUT_ROOT / base).read_bytes()).hexdigest()
    )
    return report["value"]


def solid(path):
    shape = Part.read(str(path))
    assert shape.isValid() and len(shape.Solids) == 1
    return shape.Solids[0]


findings = {}
if os.environ.get("CAD_USECASE_ONLY") != "vase":
    original = generate("bracket-r2", "bracket.FCMacro", ["Bracket"], "corner_radius = 2\n")
    parent = runner.INPUT_ROOT / "bracket-r2.FCStd"
    shutil.copyfile(original["fcstd"], parent)
    original_digest = hashlib.sha256(parent.read_bytes()).hexdigest()
    files = execute("bracket-r4", [
        {"op_id": "edit-corners", "action": "api.execute", "args": {
            "source": (fixtures / "bracket_fillet_edit.FCMacro").read_text(),
            "environment":"headless", "modules":["Part"]}},
        {"op_id": "export", "action": "document.export", "args": {
            "objects":["Bracket"], "formats":["fcstd","step","stl"], "basename":"model"}},
    ], parent.name)
    bracket = solid(files["step"])
    assert hashlib.sha256(parent.read_bytes()).hexdigest() == original_digest
    assert abs(solid(original["step"]).Volume - bracket.Volume) > 1
    assert all(abs(a-b)<1e-6 for a,b in zip(
        (bracket.BoundBox.XLength, bracket.BoundBox.YLength, bracket.BoundBox.ZLength), (92,58,62)))
    base = "bracket.FCStd"
    shutil.copyfile(files["fcstd"], runner.INPUT_ROOT / base)
    state = json.loads(Path(files["state"]).read_text())
    assert {"BaseMount.PitchX", "BaseMount.PitchY"} <= {p["id"] for p in state["parameters"]}
    execute("bracket-pitch-edit", [
        {"op_id": "spacing", "action": "property.set", "args": {"object": "BaseMount", "property": "PitchX", "value": 54}},
        {"op_id": "pitch-export", "action": "document.export", "args": {"objects": ["Bracket"], "formats": ["fcstd", "step"], "basename": "model"}},
    ], base)
    fea_output = root / "bracket-fea"
    fea_output.mkdir(exist_ok=True)
    load_case = json.loads((fixtures / "bracket_load_case.json").read_text())
    result = run_engineering({"params":load_case, "inputs":{"base":base}}, runner.INPUT_ROOT, fea_output)
    analysis = json.loads(Path(result["files"]["engineering_report"]).read_text())
    assert analysis["source_fcstd_sha256"] == hashlib.sha256((runner.INPUT_ROOT / base).read_bytes()).hexdigest()
    # Four 3.6 mm cylindrical walls across the 5 mm plate, independently of the mesh.
    assert abs(analysis["loaded_surface_mesh_area_mm2"] / (4 * 3.141592653589793 * 3.6 * 5) - 1) < 0.06
    assert analysis["force_balance_relative_error"] < 1e-4 and analysis["maximum"]["displacement_mm"] > 0
    findings["mounting_face_analysis"] = {k: analysis[k] for k in (
        "maximum", "support_node_count", "loaded_surface_mesh_area_mm2", "force_balance_relative_error")}
    findings["motor_intersection_mm3"] = measure(
        base, "intersection_volume", "Bracket", "Motor"
    )
    findings["base_intersection_mm3"] = measure(
        base, "intersection_volume", "Bracket", "MountingBase"
    )
    findings["driver_sweeps_mm3"] = {
        f"{group}Driver{i}": measure(
            base, "axial_sweep_intersection", f"{group}Driver{i}", "Bracket", 48
        )
        for group in ("Motor", "Base")
        for i in range(4)
    }
    findings["driver_static_obstruction_mm3"] = measure(
        base, "intersection_volume", "MotorDriver0", "Obstruction"
    )
    findings["driver_swept_obstruction_mm3"] = measure(
        base, "axial_sweep_intersection", "MotorDriver0", "Obstruction", 48
    )
    assert (
        max(
            findings["motor_intersection_mm3"],
            findings["base_intersection_mm3"],
            *findings["driver_sweeps_mm3"].values(),
        )
        < 1e-7
    ), findings
    assert (
        findings["driver_static_obstruction_mm3"] == 0
        and findings["driver_swept_obstruction_mm3"] > 100
    )
    doc = App.openDocument(str(runner.INPUT_ROOT / base))
    try:
        findings["screw_intersections_mm3"] = {}
        for group, mate in [("Motor", doc.Motor), ("Base", doc.MountingBase)]:
            for i in range(4):
                screw = doc.getObject(f"{group}Screw{i}").Shape
                wrong = (
                    screw.common(doc.Bracket.Shape).Volume
                    + screw.common(mate.Shape).Volume
                )
                findings["screw_intersections_mm3"][f"{group}Screw{i}"] = wrong
                assert wrong < 1e-6, (group, i, wrong)
    finally:
        App.closeDocument(doc.Name)
    source = {
        "fcstd_sha256": hashlib.sha256(Path(files["fcstd"]).read_bytes()).hexdigest(),
        "revision_id": revision,
    }
    out = root / "bracket-release"
    out.mkdir(exist_ok=True)
    task = {
        "params": {
            "kind": "release_package",
            "source": source,
            "release_name": "Bracket",
            "options": {"component_names": ["Bracket"]},
            "manufacturing_profile": {"process": "cnc", "material": "6061-T6"},
            "delivery": {
                "filename_stem": "bracket",
                "reviewed_revision_id": revision,
                "reviewed_fcstd_sha256": source["fcstd_sha256"],
                "reviewed_component_names": ["Bracket"],
                "required_formats": ["fcstd", "step", "bom_csv"],
                "required_fields": ["material", "stock"],
                "fields": {"material": "6061-T6", "stock": "100 x 65 x 65 mm"},
            },
        },
        "inputs": {"base": base},
    }
    # Requiring a native file on a work order does not authorize disclosure
    # of the rest of an assembly. Keep this negative case before opting in.
    with tempfile.TemporaryDirectory() as denied:
        try:
            run_release(task, runner.INPUT_ROOT, Path(denied))
        except EngineeringError as exc:
            assert exc.code == "release_work_order_incomplete", exc
        else:
            raise AssertionError("Partial release silently included the full source")
        assert not (Path(denied) / "engineering-release.zip").exists()
        assert not (Path(denied) / "release/bracket.FCStd").exists()
    task["params"]["options"]["include_full_source"] = True
    receipt = run_release(task, runner.INPUT_ROOT, out)
    with zipfile.ZipFile(receipt["files"]["engineering_bundle"]) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["fcstd_scope"] == "complete immutable source document"
        assert hashlib.sha256(package.read("bracket.FCStd")).hexdigest() == source["fcstd_sha256"]
        assert {"bracket.step", "bom.csv"} <= set(package.namelist())
    bom = json.loads(Path(receipt["files"]["release_bom_json"]).read_text())
    assert [row["kernel_name"] for row in bom["rows"]] == ["Bracket"]
    delivered = solid(receipt["files"]["release_step"])
    assert bracket.cut(delivered).Volume < 1e-7 and delivered.cut(bracket).Volume < 1e-7
    handoff = json.loads((out / "release/engineering-handoff.json").read_text())
    assert (
        abs(handoff["material"]["estimated_mass_g"] - delivered.Volume * 2.7 / 1000)
        < 1e-6
    )
    assert (out / "release/bracket.draft.pdf").read_bytes().startswith(b"%PDF-")
    findings["bracket_mass_g"] = handoff["material"]["estimated_mass_g"]
    findings["bracket_volume_mm3"] = delivered.Volume
    print("CAD_BRACKET=" + json.dumps(findings), flush=True)

if os.environ.get("CAD_USECASE_ONLY") != "bracket":
    original = generate("vase-original", "draped_vase.FCMacro", ["Vase"])
    state = json.loads(Path(original["state"]).read_text())
    assert {"FrontFolds.Spread", "LeftHem.Opening"} <= {
        p["id"] for p in state["parameters"]
    }
    base = "vase.FCStd"
    shutil.copyfile(original["fcstd"], runner.INPUT_ROOT / base)
    operations = [
        {
            "op_id": "front",
            "action": "property.set",
            "args": {"object": "FrontFolds", "property": "Spread", "value": 0},
        },
        {
            "op_id": "hem",
            "action": "property.set",
            "args": {"object": "LeftHem", "property": "Opening", "value": 6},
        },
        {
            "op_id": "edited-export",
            "action": "document.export",
            "args": {"formats": ["fcstd", "step", "stl"], "basename": "model"},
        },
    ]
    edited = execute("vase-edited", operations, base)
    before, after = (solid(result["step"]) for result in (original, edited))
    changed = before.cut(after).Volume + after.cut(before).Volume
    assert changed > 100

    def compare_region(lengths, corner):
        box = Part.makeBox(*lengths, App.Vector(*corner))
        a, b = before.common(box), after.common(box)
        return a.cut(b).Volume + b.cut(a).Volume

    for key, lengths, corner in [
        ("back", (120, 50, 180), (-60, 0, -5)),
        ("foot", (120, 120, 2), (-60, -60, -0.1)),
        ("rim", (120, 120, 8), (-60, -60, 157)),
    ]:
        findings[key + "_difference_mm3"] = compare_region(lengths, corner)
        assert findings[key + "_difference_mm3"] < 1e-5
    for shape, expected in [(before, 3), (after, 1)]:
        # Cut across the peaks at midheight: disconnected intervals count visible front lobes.
        section = Part.makeLine(App.Vector(-35, -35.5, 55), App.Vector(35, -35.5, 55))
        assert len(shape.common(section).Edges) == expected
    gap_probe = Part.makeLine(App.Vector(-34, -20.5, 3), App.Vector(-34, -13, 3))
    slit_widths = []
    for shape in (before, after):
        gaps = gap_probe.cut(shape).Edges
        assert len(gaps) == 1, [(g.Length, g.CenterOfMass) for g in gaps]
        slit_widths.append(gaps[0].Length)
    assert 1.9 < slit_widths[0] < 2.0 and 5.8 < slit_widths[1] < 6.0, slit_widths
    findings["left_hem_gap_at_z3_mm"] = slit_widths
    shutil.copyfile(edited["fcstd"], runner.INPUT_ROOT / "vase-edited.FCStd")
    source = {
        "revision_id": revision,
        "fcstd_sha256": hashlib.sha256(Path(edited["fcstd"]).read_bytes()).hexdigest(),
    }
    out = root / "vase-release"
    out.mkdir(exist_ok=True)
    run_release(
        {
            "params": {
                "kind": "release_package",
                "source": source,
                "release_name": "Vase",
                "options": {"include_slice_preview": True},
                "manufacturing_profile": {
                    "process": "fdm",
                    "material": "PLA",
                    "nozzle_diameter_mm": 0.4,
                    "layer_height_mm": 0.2,
                    "build_volume_mm": [220, 220, 250],
                },
            },
            "inputs": {"base": "vase-edited.FCStd"},
        },
        runner.INPUT_ROOT,
        out,
    )
    slicing = json.loads((out / "release/slicing-report.json").read_text())
    assert (
        slicing["source"] == source
        and slicing["layers"] == 800
        and slicing["last_layer_z_mm"] == 160
    )
    assert (
        slicing["stl_sha256"]
        == hashlib.sha256((out / "design.stl").read_bytes()).hexdigest()
    )
    findings["release_sliced_layers"] = slicing["layers"]
    findings["changed_volume_mm3"] = changed
    print("CAD_VASE=" + json.dumps(findings), flush=True)

    # A new instance must survive an earlier explicit export. Test the resulting
    # solids in the actual slicer, both on the bed and in assembly position.
    for label, offset in [("on-bed", [25, 0, 0]), ("floating", [0, 0, 4.6])]:
        doc = App.newDocument("Pair")
        part = doc.addObject("Part::Feature", "Base")
        part.Shape = Part.makeBox(20, 12, 4)
        formats = {"formats": ["fcstd", "step", "stl"]}
        runner._document_export(doc, {**formats, "objects": ["Base"]})
        runner._assembly_instance(doc, {"source": "Base", "object": "Second", "translation_mm": offset})
        doc.recompute()
        runner._document_export(doc, formats)
        model = runner.INPUT_ROOT / f"{label}.FCStd"
        doc.saveAs(str(model))
        App.closeDocument(doc.Name)
        target = root / label
        target.mkdir(exist_ok=True)
        params = {
            "kind": "release_package", "release_name": label,
            "source": {"revision_id": revision, "fcstd_sha256": hashlib.sha256(model.read_bytes()).hexdigest()},
            "options": {"include_slice_preview": True},
            "manufacturing_profile": {"process": "fdm", "material": "PETG", "nozzle_diameter_mm": 0.6,
                                      "layer_height_mm": 0.3, "build_volume_mm": [220, 220, 250]},
        }
        try:
            run_release({"params": params, "inputs": {"base": model.name}}, runner.INPUT_ROOT, target)
        except EngineeringError as exc:
            assert label == "floating" and exc.code == "release_slice_placement", exc
            continue
        assert label == "on-bed"
        folder = target / "release"
        assert len(Part.read(str(folder / "design.step")).Solids) == 2
        assert json.loads((folder / "manifest.json").read_text())["bom"]["instance_count"] == 2
        assert "; filament_type = PETG" in (folder / "reference-preview.gcode").read_text()
print("CAD_USE_CASES_OK", flush=True)
