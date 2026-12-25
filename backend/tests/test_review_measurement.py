import pytest

from app.agent.durable_plan import resolve_solid_count_policy
from app.contracts.feature_patterns import pattern_matches
from app.validation.feature_evidence import failed_measurement_signature


@pytest.mark.parametrize(
    "selector",
    [
        {"component_region": {"min_mm": [0] * 3, "max_mm": [10] * 3}},
        {"frame": "selected_object", "object_ref": {"feature_id": "left"}},
        {"region_min_mm": [-1] * 3, "region_max_mm": [15] * 3},
    ],
)
def test_local_solid_count_is_never_a_file_count(selector):
    plan = {
        "operation": "generate",
        "model_kind": "assembly",
        "steps": [{"kind": "model", "step_key": "all"}],
        "design_brief": {
            "acceptance": {
                "checks": [{"kind": "solid_count", "scope": selector, "nominal": 1}]
            }
        },
    }
    assert (
        resolve_solid_count_policy(plan)["steps"]["all"]["expected_solid_count"] is None
    )


def test_repair_compares_readings_paired_with_passages():
    def signature(x, values, method="concave_cylindrical_passages", *, legacy=False):
        passages = [
            {"origin": [p, 0, 0], "axis": [0, 0, 1], "diameter": v}
            for p, v in zip(x, values)
        ]
        return failed_measurement_signature(
            [
                {
                    "check_id": "d",
                    "outcome": "failed",
                    "method": method,
                    "measured": values,
                    "details": {
                        "quantity": "diameter",
                        "hole_inventory": {"passages": passages},
                    },
                }
            ], legacy=legacy
        )

    assert signature([-12, 12], [2, 4], legacy=True) != signature([12, -12], [4, 2], legacy=True)
    assert signature([-12, 12], [2, 4]) == signature([12, -12], [4, 2])
    assert signature([-12, 12], [2, 4]) != signature([-12, 12], [4, 2])


def test_relative_pitch_and_positions_share_the_same_frame():
    points = [[3, 0], [0, 3], [-3, 0], [0, -3]]
    rows = [
        dict(
            center=[x + 42, y - 19],
            origin=[42, -19],
            axis=[0, 0, 1],
            diameter=2,
            depth=4,
        )
        for x, y in points
    ]
    spec = dict(
        feature="bore",
        centers=points,
        center_frame="bounds_center",
        pitch_diameter=6,
        equally_spaced=True,
    )
    assert pattern_matches(spec, rows, 1e-7)
    assert not pattern_matches(dict(spec, pitch_diameter=5), rows, 1e-7)
    assert not pattern_matches(dict(spec, center_frame="world"), rows, 1e-7)


def test_merge_base_ignores_shortcuts_to_older_ancestors_and_refuses_criss_cross():
    from app.services.document_diff import common_ancestor

    def node(parent=None, merge=None):
        return dict(parent_revision_id=parent, merge_source=merge)

    graph = dict(
        m0=node(),
        m1=node("m0"),
        m2=node("m1"),
        a=node("m1"),
        b=node("a"),
        left=node("b", "m0"),
    )
    assert common_ancestor(graph, "left", "m2") == "m1"
    graph.update(right=node("m2", "a"), another=node("m2", "left"))
    with pytest.raises(ValueError, match="多个"):
        common_ancestor(graph, "right", "another")


def test_component_selection_certificate_binds_the_local_region_and_measurement_method():
    from app.contracts.geometry_request import verify_component_selection
    scope = dict(frame="bounds_min", region_min_mm=[0,0,0], region_max_mm=[12,12,12])
    check = dict(scope=scope, kind="overall_dimension")
    proof = dict(solid_index=0, method="unique_positive_volume_overlap", clipped=False,
                 selection_uses_nominal=False, actual_bounds_mm=[1,1,1,11,11,11],
                 region=dict(min_mm=[1]*3, max_mm=[13]*3))
    row = dict(outcome="passed", details=dict(resolved_frame_origin_mm=[1]*3, component_selection=proof))
    verify_component_selection(check, row)
    for change in [None, {"solid_index": -1}, {"clipped": True}, {"selection_uses_nominal": True},
                   {"region": dict(min_mm=[0]*3,max_mm=[12]*3)}, {"actual_bounds_mm":[0]*6}]:
        stale = dict(row["details"], component_selection={**proof, **change} if change else None)
        with pytest.raises(ValueError, match="component"):
            verify_component_selection(check, dict(row, details=stale))
    verify_component_selection(check, dict(outcome="indeterminate", details={}))
