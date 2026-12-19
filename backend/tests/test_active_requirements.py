"""Exercise the planner, typed compiler and frozen checks using fixed provider turns."""
import pytest

from app.agent.durable_plan import enforce_design_validation
from app.contracts.feature_patterns import pattern_matches
from app.freecad.operation_compiler import compile_common_generation
from app.models.schemas import DesignQuestion
from tests.test_prompt_requirements import new_plan


PLATE = "做一块长100mm，宽50mm，厚5mm的平板。"
BORED = PLATE + "含一个直径4mm的通孔。"


def plate(width):
    return dict(description="平板", part_type="plate",
                dimensions=dict(length=100, width=width, thickness=5))


def values(contract, kind):
    return [c.comparison.value for c in contract.checks if c.kind == kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,revision", [
    (PLATE, "宽度改回50mm。"), (PLATE, "宽度恢复为50mm。"), (PLATE, "恢复原宽度。"),
    (PLATE, "把宽度调整到50mm。"), ("做一块100×50×5mm的平板。", "宽度从60mm改回50mm。"),
])
async def test_last_edit_wins_without_mutating_or_retrying_a_correct_design(initial, revision):
    service, cad = await new_plan(initial, "宽度改为60mm。", revision, proposal=plate(50))
    assert len(service.planner._client.requests) == 1
    assert cad.dimensions == plate(50)["dimensions"]
    contract = cad.design_brief.acceptance
    assert not contract.verification_limits
    assert sorted(values(contract, "overall_dimension")) == [5, 50, 100]
    assert revision in contract.objective and "60mm" in contract.objective
    ops = compile_common_generation(cad.model_dump(mode="json"), output_formats=("step",))
    assert next(o.args["geometry"]["height_mm"] for o in ops.operations if o.action == "sketch.add_geometry") == 50


@pytest.mark.asyncio
async def test_repeated_stale_design_never_dispatches_or_changes_target():
    with pytest.raises(ValueError, match="confirmed edit"):
        await new_plan(PLATE, "宽度改为60mm。", "宽度改回50mm。",
                       proposal=plate(60), correction=plate(60))


@pytest.mark.asyncio
async def test_feature_retirement_and_reintroduction():
    _, solid = await new_plan(BORED, "取消通孔，改成实心板。", proposal=plate(50))
    checks = solid.design_brief.acceptance.checks
    assert not any(c.kind.startswith("hole_") for c in checks)
    assert {(c.pattern.through, c.pattern.count) for c in checks if c.pattern} == {(True, 0), (False, 0)}
    assert all(pattern_matches(c.pattern.model_dump(), [], 1e-6) for c in checks if c.pattern)
    for through in (True, False):
        assert not all(pattern_matches(c.pattern.model_dump(), [{"through":through,"diameter":4}], 1e-6)
                       for c in checks if c.pattern)
    _, again = await new_plan(BORED, "取消通孔。", "重新增加一个直径6mm的通孔。", proposal=plate(50))
    assert values(again.design_brief.acceptance, "hole_diameter") == [6]
    assert not any(c.pattern and c.pattern.count == 0 for c in again.design_brief.acceptance.checks)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["通孔直径改为6mm。", "不要取消通孔，孔径改为6mm。"])
async def test_only_hole_diameter_changes(edit):
    service, cad = await new_plan(BORED, edit, proposal=plate(50))
    contract = cad.design_brief.acceptance
    assert values(contract, "hole_diameter") == [6]
    assert values(contract, "hole_depth") == [5]
    assert values(contract, "hole_through") == [1]
    assert values(contract, "hole_count") == [1]
    assert not any(c.pattern and c.pattern.diameter == 4 for c in contract.checks)
    assert not contract.verification_limits
    assert compile_common_generation(cad.model_dump(mode="json"), output_formats=("step",)) is None
    policy = enforce_design_validation(service.compose_freecad_generation(BORED, cad), autonomous=True).validation_policy
    assert policy.geometry.repair_budget > 0 and policy.visual.repair_budget == policy.dfm.repair_budget == 0


@pytest.mark.asyncio
async def test_component_owns_all_sizes_in_its_clause():
    text = "底板长100mm，宽50mm，厚5mm。上盖长90mm，宽40mm，厚3mm。"
    assembly = dict(description="组件", part_type="assembly")
    _, question = await new_plan(text, "宽度改为60mm。", proposal=assembly)
    assert isinstance(question, DesignQuestion)
    _, cad = await new_plan(text, "上盖宽度改为60mm。", proposal=assembly)
    contract = cad.design_brief.acceptance
    assert not values(contract, "overall_dimension")
    limits = str(contract.verification_limits)
    assert "底板宽50mm" in limits and "上盖宽度改为60mm" in limits and "宽40mm" not in limits


@pytest.mark.asyncio
@pytest.mark.parametrize("text,answer,kind,new", [
    ("边长50mm的正方体", "边长改为60mm", "cube_edge", 60),
    ("球体直径50mm", "直径改为60mm", "sphere_diameter", 60),
    ("盒子壁厚2mm", "壁厚改为3mm", "wall_thickness", 3),
])
async def test_non_plate_nominals_follow_revisions_without_reclassifying_the_design(text, answer, kind, new):
    proposal = dict(description="设计", part_type="custom", features=["cylinder cut"])
    _, cad = await new_plan(text, answer, proposal=proposal)
    assert values(cad.design_brief.acceptance, kind) == [new]
    assert cad.part_type == "custom" and cad.features == proposal["features"]


@pytest.mark.asyncio
async def test_derived_diameter_cannot_reappear_as_two_old_extent_targets():
    _, cad = await new_plan("圆盘外径50mm，厚5mm。", "外径改为60mm。", proposal=dict(description="圆盘"))
    contract = cad.design_brief.acceptance
    assert sorted(values(contract, "overall_dimension")) == [5, 60, 60]
    assert [c.pattern.diameter for c in contract.checks if c.pattern] == [60]


@pytest.mark.asyncio
async def test_unbound_change_cannot_pass_on_another_covered_dimension():
    _, cad = await new_plan(PLATE, "长度改为110mm，宽度改为60。", proposal=dict(description="板"))
    assert "宽度改为60" in str(cad.design_brief.acceptance.verification_limits)
    assert 50 not in values(cad.design_brief.acceptance, "overall_dimension")
    _, cad = await new_plan(PLATE + "带R2圆角。", "取消圆角。", proposal=plate(50))
    assert cad.design_brief.acceptance.verification_limits
    assert not any(c.pattern and c.pattern.feature == "blend" for c in cad.design_brief.acceptance.checks)


@pytest.mark.asyncio
async def test_corner_hole_offset_is_measured_for_each_hole():
    _, cad = await new_plan("做一块100×60×5mm的板，四角各有一个 Ø6 通孔，孔中心距离两侧边缘 10mm。",
                            proposal=plate(60))
    contract = cad.design_brief.acceptance
    assert not values(contract, "hole_position")
    group, = [c.pattern.model_dump() for c in contract.checks if c.pattern]
    assert group["edge_offset"] == 10 and group["count"] == 4
    holes = [dict(center=(x,y), origin=(50,30), axis=(0,0,1), diameter=6, depth=5, through=True,
                  edge_distances=(10,10)) for x in (10,90) for y in (10,50)]
    assert pattern_matches(group, holes, 1e-6) is True
    holes[0].update(center=(11,10), edge_distances=(11,10))
    assert pattern_matches(group, holes, 1e-6) is False
    holes[0].pop("edge_distances")
    assert pattern_matches(group, holes, 1e-6) is None


@pytest.mark.asyncio
async def test_drawing_cannot_drop_user_partitions_to_make_dimensions_fit():
    original = "收纳盒三视图，整体外形：长240mm × 宽160mm × 高200mm。左区：长140mm，右区：长100mm，竖直隔断厚度5mm。"
    proposal = dict(description="双格", part_type="profile_2d", features=[],
                    dimensions=dict(length=240, width=160, height=200, left_length=125, right_length=110, divider_thickness=5))
    service, question = await new_plan(original, proposal=proposal, formats=("dxf",))
    assert "245" in question.question and not service.planner._client.requests
    _, cad = await new_plan(original, "改为双格，原多层及侧槽取消，左净长125、右净长110、隔板5毫米，保留外形240×160×200毫米。",
                            proposal=proposal, formats=("dxf",))
    assert cad.dimensions["front_x"] == 240


@pytest.mark.asyncio
async def test_restored_floor_width_is_used_for_drawing_and_validation():
    _, cad = await new_plan("平面图，面宽8米，进深6米。", "面宽改为9米。", "面宽恢复为8米。",
                            proposal=dict(description="平面图", part_type="profile_2d", features=[],
                                          dimensions=dict(envelope_width_mm=8000, envelope_depth_mm=6000)),
                            formats=("dxf",))
    assert cad.dimensions["x"] == cad.dimensions["envelope_width_mm"] == 8000


@pytest.mark.asyncio
@pytest.mark.parametrize("incorrect", [{"wall_thickness_mm": 50}, {}])
async def test_planner_must_preserve_stated_wall_thickness_even_when_omitted(incorrect):
    base = dict(envelope_width_mm=8000, envelope_depth_mm=7200)
    def drawing(**extra):
        return dict(description="户型", part_type="profile_2d", features=[], dimensions={**base, **extra})

    service, cad = await new_plan("平面图，面宽8米，进深7.2米，墙体厚200mm。", "墙厚改为15厘米。",
                                  proposal=drawing(**incorrect), correction=drawing(wall_thickness_mm=150),
                                  formats=("dxf",))
    assert len(service.planner._client.requests) == 2
    assert cad.dimensions["wall_thickness_mm"] == 150


@pytest.mark.asyncio
async def test_equal_total_clearance_does_not_allow_swapping_compartments():
    text = "三视图，整体外形长240mm，左净长125、右净长110、隔板厚5mm。"
    def proposal(left, right):
        return dict(description="双格", part_type="profile_2d", features=[], dimensions=dict(
            length=240, width=160, height=200, left_length=left, right_length=right, divider_thickness=5))

    service, cad = await new_plan(text, proposal=proposal(110, 125), correction=proposal(125, 110), formats=("dxf",))
    assert len(service.planner._client.requests) == 2
    assert cad.dimensions["left_length"] == 125


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["把一个通孔改成两个通孔。", "孔数改为2个。"])
async def test_count_changes_once_and_preserves_diameter_and_depth(edit):
    _, cad = await new_plan(BORED, edit, proposal=plate(50))
    a = cad.design_brief.acceptance
    assert not a.verification_limits
    assert values(a, "hole_count") == [2]
    assert values(a, "hole_diameter") == [4]
    assert values(a, "hole_depth") == [5]


@pytest.mark.asyncio
async def test_zero_count_and_restored_holes():
    _, cad = await new_plan(BORED, "孔数改为0个。", proposal=plate(50))
    a = cad.design_brief.acceptance
    assert not a.verification_limits and not any(c.kind.startswith("hole_") for c in a.checks)
    assert {(c.pattern.through, c.pattern.count) for c in a.checks if c.pattern} == {(True, 0), (False, 0)}
    _, cad = await new_plan(BORED, "取消通孔。", "恢复原来的孔，孔径改为6mm。", proposal=plate(50))
    a = cad.design_brief.acceptance
    assert values(a, "hole_count") == [1] and values(a, "hole_diameter") == [6]
    assert not any(c.pattern and c.pattern.count == 0 for c in a.checks)
    _, cad = await new_plan(PLATE + "不要通孔。", "改为增加一个直径6mm的通孔。", proposal=plate(50))
    a = cad.design_brief.acceptance
    assert not a.verification_limits and values(a, "hole_diameter") == [6]
    assert not any(c.pattern and c.pattern.count == 0 for c in a.checks)


@pytest.mark.asyncio
async def test_blind_conversion_removes_derived_depth():
    _, cad = await new_plan(BORED, "通孔改为盲孔，深3mm。", proposal=plate(50))
    a = cad.design_brief.acceptance
    assert not values(a, "hole_through") and not values(a, "hole_depth")
    check, = [c for c in a.checks if c.pattern]
    assert check.source_kind == "confirmed" and check.pattern.through is False
    assert check.pattern.depth == 3 and check.pattern.diameter == 4
    assert not a.verification_limits


@pytest.mark.asyncio
async def test_edge_change_preserves_layout_without_reactivating_old_distance():
    initial = PLATE + "四角各一个直径6mm的通孔，孔中心距边缘10mm。"
    _, cad = await new_plan(initial, "孔中心距边缘改为12mm。", proposal=plate(50))
    a = cad.design_brief.acceptance
    check, = [c for c in a.checks if c.pattern]
    assert check.pattern.edge_offset == 12 and check.source_kind == "confirmed"
    assert check.pattern.count == 4 and check.pattern.diameter == 6 and not a.verification_limits
    _, cad = await new_plan(initial, "孔中心距边缘改为12。", proposal=plate(50))
    a = cad.design_brief.acceptance
    assert a.verification_limits and all(c.pattern is None or c.pattern.edge_offset is None for c in a.checks)


@pytest.mark.asyncio
async def test_box_template_cannot_discard_an_extra_design_parameter():
    dims = dict(length=100, width=50, height=25, wall_thickness=3)
    _, cad = await new_plan("长100mm，宽50mm，高25mm的盒子。", proposal=dict(
        description="开口盒", part_type="box", dimensions=dims))
    assert cad.dimensions == dims
    assert compile_common_generation(cad.model_dump(mode="json"), output_formats=("step",)) is None


@pytest.mark.asyncio
async def test_native_edit_requires_both_confirmed_width_and_cancelled_hole():
    from app.agent.planner import Planner
    from tests.test_prompt_requirements import V2, inputs
    from tests.test_freecad_agent_tools import ProviderTurns, call

    _, objective, sources = inputs("把宽度改为50mm，增加一个直径4mm的通孔。", "宽度改为60mm，取消通孔。",
                                   operation="modify")
    proposal = dict(description="调整宽度", modification_type="dimension_change", target_params={"width": 60},
                    acceptance=dict(schema_version=V2, checks=[dict(check_id="f1", kind="overall_dimension",
                        source_kind="confirmed", source_quote="宽度改为60mm", binding_ref="answer-1",
                        description="宽度", comparison=dict(op="eq", value=60, unit="mm"),
                        scope=dict(axis=[0, 1, 0]))]))
    planner = Planner()
    planner._client = ProviderTurns([call("submit_modification_plan", proposal)])
    plan = await planner.plan_modification([dict(role="user", content=objective)], "", require_acceptance=True,
                                           acceptance_version=V2, requirement_sources=sources)
    assert values(plan.acceptance, "overall_dimension") == [60]
    check, = [c for c in plan.acceptance.checks if c.pattern]
    assert check.pattern.count == 0 and check.pattern.through is True and check.source_kind == "confirmed"
    assert check.check_id != "f1" and check.source_quote == "取消通孔"


def test_direct_removal_is_checked_whole_part_only_when_unscoped():
    from app.validation.requirement_binding import bind_acceptance_proposal

    for objective, kinds in [("取消通孔。", {True}), ("改成实心板。", {True, False}),
                             ("取消左侧的通孔。", set()), ("不要取消通孔。", set())]:
        proposal = dict(checks=[])
        bind_acceptance_proposal(objective, proposal)
        checks = proposal["checks"]
        assert {c["pattern"]["through"] for c in checks} == kinds
        assert len(checks) == len(kinds)
        assert all(c["pattern"]["count"] == 0 for c in checks)
