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
    def signature(x, values, method="concave_cylindrical_passages"):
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
            ]
        )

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
