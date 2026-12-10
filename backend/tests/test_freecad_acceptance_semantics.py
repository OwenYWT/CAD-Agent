"""Counterexamples from independent acceptance; compiler may safely decline."""
import pytest

from app.freecad.operation_compiler import compile_common_generation


@pytest.mark.parametrize("features,constraints", [
    (["hole:count=4,diameter=6,through_all,positions=four_corners"],
     ["each hole center is 10mm from adjacent edges", "no hole at center"]),
    (["hole:diameter=6,depth=3,blind,center=(20,20)"],
     ["must not break through 8mm plate"]),
    (["hole:diameter=6,center=(20,20)", "hole:diameter=10,center=(70,50)"],
     ["exactly two holes"]),
    (["through_hole:diameter=6,count=1,position=centered"],
     ["add an engraved serial number on the top face"]),
])
def test_compiler_declines_semantics_outside_its_complete_grammar(features, constraints):
    requirements = {
        "part_type": "plate",
        "dimensions": {"length": 80, "width": 60, "thickness": 8, "hole_diameter": 6},
        "features": features, "constraints": constraints,
    }
    assert compile_common_generation(requirements, output_formats=("step", "stl")) is None


def test_compiler_does_not_turn_a_bracket_into_a_plain_box():
    assert compile_common_generation({
        "part_type": "bracket", "dimensions": {"width": 80, "depth": 60, "height": 8},
        "features": [], "constraints": [],
    }, output_formats=("step",)) is None


def test_compiler_builds_a_box_from_canonical_cube_requirements():
    result = compile_common_generation({
        "part_type": "box",
        "dimensions": {"length": 100, "width": 100, "height": 100},
        "features": ["base_box:length=100,width=100,height=100"],
        "constraints": ["sketch_fully_constrained=true"],
    }, output_formats=("step", "stl"))

    assert result is not None
    assert any(op.action == "sketch.add_geometry" for op in result.operations)
    assert any(op.action == "feature.pad" for op in result.operations)
    assert result.operations[-1].action == "document.export"


def test_compiler_declines_primitive_when_natural_language_requires_a_cut():
    requirements = {
        "part_type": "cylinder",
        "dimensions": {"diameter": 60, "height": 150},
        "features": ["base_cylinder:diameter=60,height=150"],
        "constraints": ["sketch_fully_constrained=true"],
        "description": "Remove a rectangular block from the upper positive-X side.",
        "design_brief": {
            "functional_requirements": ["The rectangular cut opens at the top and positive-X side."]
        },
    }

    assert compile_common_generation(requirements, output_formats=("step", "stl")) is None


def test_existing_singular_centered_hole_grammar_remains_supported():
    # Actual persisted output of the existing requirements planner. A singular
    # centered-hole descriptor has one position; an explicit non-one count or
    # any pattern/offset/depth must still leave this compiler.
    result = compile_common_generation({
        "part_type": "plate", "dimensions": {"width": 60, "depth": 40, "thickness": 8},
        "features": ["through_hole:diameter=6,position=centered"],
        "constraints": ["sketch_fully_constrained=true", "hole_centered=true"],
    }, output_formats=("step", "stl"))
    assert result is not None
    assert sum(op.action == "feature.hole" for op in result.operations) == 1


def test_exact_negative_edge_constraint_is_consumed_not_dropped():
    request = {"part_type": "plate", "dimensions": {"length": 60, "width": 40, "thickness": 8},
        "features": ["through_hole:diameter=6,count=1,position=centered"],
        "constraints": ["hole_position=centered", "no_unrequested_fillets_or_chamfers=true"]}
    assert compile_common_generation(request, output_formats=("step",)) is not None
    request["features"].append("fillet:radius=1,edges=all_outer")
    assert compile_common_generation(request, output_formats=("step",)) is None


@pytest.mark.parametrize("part_type,dimensions", [
    ("plate", {"width":60,"depth":40,"thickness":8}),
    ("cylinder", {"diameter":20,"height":30}),
])
def test_compiler_does_not_translate_geometry_to_satisfy_coordinate_constraints(part_type,dimensions):
    plan = compile_common_generation({"part_type":part_type,"dimensions":dimensions,
        "features":[],"constraints":[]}, output_formats=("step",))
    assert plan is not None
    geometry = next(op.args["geometry"] for op in plan.operations if op.action.startswith("sketch.add_") and "geometry" in op.args)
    assert geometry.get("corner",geometry.get("center")) == {"x":0,"y":0}
