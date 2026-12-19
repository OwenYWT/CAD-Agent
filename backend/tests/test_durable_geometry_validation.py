"""Geometry gate contracts and deterministic sandbox analysis tests."""
from __future__ import annotations

import json

import ezdxf
import numpy as np
import pytest
import trimesh

from app.contracts.geometry_request import is_fused_assembly_preview
from app.validation.durable_geometry import (
    DurableGeometryReport,
    geometry_failure,
    indeterminate_geometry_report,
)
from sandbox.geometry_validation import (
    _acceptance_issue_strings,
    validate_geometry_files,
)


def _write_box(tmp_path, dimensions=(20, 10, 4)):
    stl = tmp_path / "box.stl"
    trimesh.creation.box(extents=dimensions).export(stl)
    return stl


def test_valid_stl_solid_passes_with_measured_dimensions(tmp_path):
    from sandbox.geometry_validation import _dimension_error
    assert _dimension_error((20, 10, 4), {'x': 20, 'z': 4}, world_axes=True) == 0
    assert _dimension_error((20, 10, 4), {'x': 10, 'y': 20}, world_axes=True) == 1
    stl = _write_box(tmp_path)
    report = validate_geometry_files(
        [{"role": "stl", "format": "stl", "path": str(stl)}],
        expected_dimensions={"length": 20, "width": 10, "height": 4},
    )
    validated = DurableGeometryReport.model_validate(report)
    assert validated.outcome == "passed"
    assert validated.artifact_kind == "solid"
    assert all(item.valid for item in validated.artifacts)
    assert validated.artifacts[0].solid_count == 1
    assert validated.artifacts[0].is_watertight is True


def test_touching_assembly_stl_preview_can_be_fused_when_step_keeps_two_solids():
    acceptance = {
        "checks": [
            {
                "kind": "assembly_predicate",
                "scope": {"assembly_measurement": "body_lid_fit"},
            }
        ]
    }

    assert is_fused_assembly_preview('stl', 2, 2, acceptance, {'modeling_backend': 'cadquery'})
    assert not is_fused_assembly_preview('stl', 2, 2, acceptance, {'modeling_backend': 'freecad'})


def test_fused_stl_preview_does_not_hide_missing_step_component():
    acceptance = {
        "checks": [
            {
                "kind": "assembly_predicate",
                "scope": {"assembly_measurement": "body_lid_fit"},
            }
        ]
    }

    assert not is_fused_assembly_preview('stl', 2, 1, acceptance, {'modeling_backend': 'cadquery'})


def test_acceptance_issue_strings_preserve_measurement_root_cause():
    acceptance = {
        "checks": [
            {"check_id": "assembly-envelope-length", "required": True},
            {"check_id": "body-lid-fit", "required": True},
        ]
    }
    evidence = [
        {
            "check_id": "assembly-envelope-length",
            "outcome": "indeterminate",
            "issues": [
                "measurement_error:ValueError:unclassified oblique planar boundary in rectangular assembly"
            ],
        },
        {"check_id": "body-lid-fit", "outcome": "passed", "issues": []},
    ]

    assert _acceptance_issue_strings(acceptance, evidence) == [
        "acceptance:assembly-envelope-length:measurement_error:ValueError:"
        "unclassified oblique planar boundary in rectangular assembly"
    ]


def test_stl_duplicate_triangle_is_normalized_without_filling_holes(tmp_path):
    original = trimesh.creation.box(extents=(20, 10, 4))
    mesh = trimesh.Trimesh(
        vertices=np.array(original.vertices),
        faces=np.vstack((original.faces, original.faces[0])),
        process=False,
    )
    path = tmp_path / "duplicate-face.stl"
    mesh.export(path)

    report = DurableGeometryReport.model_validate(
        validate_geometry_files(
            [{"role": "stl", "format": "stl", "path": str(path)}],
            expected_dimensions={"length": 20, "width": 10, "height": 4},
        )
    )

    assert report.outcome == "passed"
    assert report.artifacts[0].is_watertight is True


def test_valid_dxf_profile_passes_without_fake_solid_evidence(tmp_path):
    path = tmp_path / "profile.dxf"
    document = ezdxf.new(units=ezdxf.units.MM)
    document.modelspace().add_lwpolyline(
        [(0, 0), (20, 0), (20, 10), (0, 10)],
        close=True,
    )
    document.saveas(path)
    report = DurableGeometryReport.model_validate(
        validate_geometry_files(
            [{"role": "dxf", "format": "dxf", "path": str(path)}],
            expected_dimensions={"length": 20, "width": 10},
        )
    )
    assert report.outcome == "passed"
    assert report.artifact_kind == "profile"
    assert report.artifacts[0].solid_count is None
    assert report.artifacts[0].dimensions_mm == (20.0, 10.0)


@pytest.mark.parametrize("units", [0, 1, 5, 6])
def test_dxf_geometry_rejects_non_millimetre_coordinates(tmp_path, units):
    path = tmp_path / "wrong-units.dxf"
    document = ezdxf.new(units=units)
    document.modelspace().add_lwpolyline([(0, 0), (20, 0), (20, 10), (0, 10)], close=True)
    document.saveas(path)
    report = validate_geometry_files([{"role": "dxf", "format": "dxf", "path": str(path)}])
    assert report["outcome"] == "failed"
    assert any("dxf_units_not_millimetres" in issue for issue in report["issues"])


def test_non_watertight_and_dimension_mismatch_fail(tmp_path):
    mesh = trimesh.creation.box(extents=(20, 10, 4))
    mesh.update_faces(range(len(mesh.faces) - 1))
    broken = tmp_path / "broken.stl"
    mesh.export(broken)
    report = DurableGeometryReport.model_validate(
        validate_geometry_files(
            [{"role": "stl", "format": "stl", "path": str(broken)}],
            expected_dimensions={"length": 40, "width": 10, "height": 4},
        )
    )
    assert report.outcome == "failed"
    assert report.artifacts[0].is_watertight is False
    assert "stl:not_watertight" in report.issues
    assert "stl:dimension_mismatch" in report.issues


@pytest.mark.parametrize("artifact_format", ["step", "stl"])
def test_corrupt_geometry_is_indeterminate(artifact_format, tmp_path):
    path = tmp_path / f"corrupt.{artifact_format}"
    path.write_bytes(b"this is not a CAD artifact")
    report = DurableGeometryReport.model_validate(
        validate_geometry_files(
            [
                {
                    "role": artifact_format,
                    "format": artifact_format,
                    "path": str(path),
                }
            ]
        )
    )
    assert report.outcome == "indeterminate"
    assert report.artifacts[0].parseable is False
    assert any("parse_failed" in issue for issue in report.issues)


def test_required_evidence_preserves_runtime_and_maps_failed_gate_to_repair():
    report = indeterminate_geometry_report(
        outputs=(
            {
                "filename": "part.step",
                "format": "step",
                "sha256": "a" * 64,
                "size_bytes": 42,
            },
        ),
        expected_dimensions={"length": 20},
        dimension_tolerance=0.05,
        issue="object_integrity_mismatch",
    )
    evidence = report.durable_evidence(
        runtime_provenance={"image_digest": "sha256:" + "b" * 64}
    )
    assert report.outcome == "indeterminate"
    assert evidence["runtime_provenance"]["image_digest"].startswith("sha256:")

    failed = DurableGeometryReport.model_validate(
        {
            **json.loads(report.model_dump_json()),
            "outcome": "failed",
        }
    )
    failure = geometry_failure(failed)
    assert failure["category"] == "validation"
    assert failure["runtime_error_type"] == "GeometryError"


def test_floor_plan_gate_measures_walls_door_swing_and_required_annotations(tmp_path):
    from app.domain.requirement_basis import drawing_checks

    doc = ezdxf.new("R2010", units=ezdxf.units.MM, setup=True)
    m = doc.modelspace()
    for a,b in [((50,50),(600,50)),((1400,50),(2950,50)),((2950,50),(2950,1950)),
                ((2950,1950),(50,1950)),((50,1950),(50,50))]:
        m.add_lwpolyline([a,b], dxfattribs={"layer":"WALL", "const_width":100})
    path = tmp_path / "floor.dxf"
    assert drawing_checks("户型图，房名、门窗和尺寸。\n取消尺寸标注") == ["door","window","room_labels"]
    context = {"drawing_checks":drawing_checks("户型图，门窗、房间名称、尺寸标注")}
    def measure():
        doc.saveas(path)
        report = validate_geometry_files([{"path":str(path),"format":"dxf","role":"drawing"}],
            expected_dimensions={"x":3000,"y":2000,"wall_thickness":100,"door_width":800},
            measurement_context=context)
        return DurableGeometryReport.model_validate(report)

    missing = measure()
    assert missing.outcome == "failed"
    assert all(any(tag in issue for issue in missing.issues) for tag in
               ("room_labels_missing","door_swing_missing","window_missing","overall_dimension_missing"))
    m.add_text("外部图注", height=100).set_placement((-1800,4000))
    m.add_text("书房", height=100).set_placement((900,900))
    m.add_line((1100,1950),(2100,1950),dxfattribs={"layer":"WINDOWS"})
    m.add_linear_dim(override={"dimlfac":1},base=(0,-200),p1=(0,0),p2=(3000,0)).render()
    m.add_linear_dim(override={"dimlfac":1},base=(-200,0),p1=(0,0),p2=(0,2000),angle=90).render()
    arc = m.add_arc((1400,100),800,180,90,dxfattribs={"layer":"DOORS"})
    bad = measure()
    assert bad.outcome == "failed" and bad.artifacts[0].dimensions_mm == (3000,2000)
    assert any(f"ARC {arc.dxf.handle}" in issue and "270deg" in issue and "700mm" in issue for issue in bad.issues)
    arc.dxf.start_angle,arc.dxf.end_angle = 90,180
    assert measure().outcome == "passed"
    partition = m.add_lwpolyline([(2000, 50), (2000, 1950)], dxfattribs={"layer":"WALL", "const_width":50})
    assert any("wall_thickness_mismatch" in issue for issue in measure().issues)
    partition.dxf.const_width = 100
    assert measure().outcome == "passed"
    off_by_one = validate_geometry_files([{"path":str(path),"format":"dxf","role":"drawing"}],
                                         expected_dimensions={"x":3001,"y":2000})
    assert any("axis_mismatch:x" in issue for issue in off_by_one["issues"])
    arc.dxf.center = (1450,500)
    assert any("jamb_mismatch=True" in issue for issue in measure().issues)


def test_multiview_dxf_requires_distinct_measured_projections_and_anchored_dimensions(tmp_path):
    from app.agent.durable_planner import _drawing_dimensions
    from app.models.schemas import CADPlan

    doc = ezdxf.new("R2010", units=ezdxf.units.MM, setup=True)
    m = doc.modelspace()
    plan = CADPlan(description="两格收纳盒",part_type="profile_2d",features=[],dimensions={
        "length":220,"width":140,"height":80,"divider_thickness":4})
    assert _drawing_dimensions(plan,"三视图 1:1") is None
    def measure():
        path = tmp_path / "views.dxf"
        doc.saveas(path)
        return validate_geometry_files([{"path":str(path),"format":"dxf","role":"drawing"}],
                                       expected_dimensions=plan.dimensions)
    for layer,x,y,w,h in (("FRONT",0,0,220,80),("TOP",0,180,220,140),("SIDE",320,0,140,80)):
        outline = m.add_lwpolyline([(x,y),(x+w,y),(x+w,y+h),(x,y+h)],close=True,dxfattribs={"layer":layer})
        for angle,end,base in ((0,(x+w,y),(x,y-10)),(90,(x,y+h),(x-10,y))):
            dim = m.add_linear_dim(override={"dimlfac":1},base=base,p1=(x,y),p2=end,angle=angle,dxfattribs={"layer":layer+"_DIMENSIONS"})
            dim.render()
    assert any("partition_dimension_missing" in issue for issue in measure()["issues"])
    for x in (100,104):
        m.add_line((x,0),(x,80),dxfattribs={"layer":"FRONT"})
    m.add_linear_dim(override={"dimlfac":1},base=(100,90),p1=(100,80),p2=(104,80),dxfattribs={"layer":"FRONT_DIMENSIONS"}).render()
    assert measure()["outcome"] == "passed"
    dividers = [m.add_line((x,180),(x,320), dxfattribs={"layer":"TOP"}) for x in (125,129)]
    assert "drawing:partition_projection_mismatch:front:top" in measure()["issues"]
    for edge in dividers:
        edge.translate(-25,0,0)
    assert measure()["outcome"] == "passed"
    dim.dimension.dxf.text = "999"
    assert any("view_dimensions_missing:SIDE" in issue for issue in measure()["issues"])
    m.delete_entity(outline)
    assert any("view_missing:SIDE" in issue for issue in measure()["issues"])
