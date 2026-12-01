import json

import ezdxf
import pytest

from benchmark.cad_test_engine.score_dxf import score


def drawing(path, build):
    document = ezdxf.new()
    document.units = ezdxf.units.MM
    build(document.modelspace())
    document.saveas(path)


@pytest.mark.parametrize("offset", [0, 100])
@pytest.mark.parametrize("reverse", [False, True])
def test_remote_sub_tolerance_segment_is_not_erased(tmp_path, offset, reverse):
    (tmp_path / "checks.json").write_text(json.dumps({
        "schema_version": "cad-test-dxf-checks.v1", "tolerance_mm": 0.01,
    }))

    def build(space):
        space.add_line((0, 0), (30, 0))
        space.add_line((1000, offset), (1000.009, offset))

    drawing(tmp_path / "reference.dxf", build if reverse else lambda space: space.add_line((0, 0), (30, 0)))
    drawing(tmp_path / "actual.dxf", (lambda space: space.add_line((0, 0), (30, 0))) if reverse else build)
    assert score(tmp_path / "actual.dxf", tmp_path)["passed"] is False


@pytest.mark.parametrize("variant", ["arcs", "wrap", "gap", "overlap", "duplicate", "shifted"])
def test_circle_coverage_not_entity_representation(tmp_path, variant):
    (tmp_path / "checks.json").write_text(json.dumps({
        "schema_version": "cad-test-dxf-checks.v1", "tolerance_mm": 0.001,
    }))
    drawing(tmp_path / "reference.dxf", lambda space: space.add_circle((0, 0), 10))

    def build(space):
        if variant == "duplicate":
            space.add_circle((0, 0), 10)
            space.add_circle((0, 0), 10)
        else:
            center = (1, 0) if variant == "shifted" else (0, 0)
            start, middle, end = (300, 120, 300) if variant == "wrap" else (0, 180, 360)
            space.add_arc(center, 10, start, middle)
            space.add_arc(center, 10, middle + (1 if variant == "gap" else -1 if variant == "overlap" else 0), end)

    drawing(tmp_path / "actual.dxf", build)
    assert score(tmp_path / "actual.dxf", tmp_path)["passed"] is (variant in {"arcs", "wrap"})


@pytest.mark.parametrize("variant", ["lines", "split", "gap", "duplicate"])
def test_polyline_and_line_segments_have_equivalent_coverage(tmp_path, variant):
    (tmp_path / "checks.json").write_text(json.dumps({
        "schema_version": "cad-test-dxf-checks.v1", "tolerance_mm": 0.001,
    }))
    points = [(0, 0), (10, 0), (10, 10), (0, 10)]
    drawing(tmp_path / "reference.dxf", lambda space: space.add_lwpolyline(points, close=True))

    def build(space):
        vertices = points + [points[0]]
        for start, end in zip(vertices, vertices[1:]):
            if variant == "split" and start == (0, 0):
                space.add_line(start, (5, 0))
                space.add_line((5, 0), end)
            elif variant != "gap" or start != (0, 0):
                space.add_line(start, end)
        if variant == "duplicate":
            space.add_line((0, 0), (10, 0))

    drawing(tmp_path / "actual.dxf", build)
    assert score(tmp_path / "actual.dxf", tmp_path)["passed"] is (variant in {"lines", "split"})
