"""Unit contracts for planning-only durable Agent orchestration."""
from __future__ import annotations

from uuid import uuid4

import pytest

from app.agent.assembly_planner import AssemblyPart, AssemblyPlan
from app.agent.durable_plan import ConfirmationPolicy
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.multi_step import BuildPhase, BuildPlan, BuildStep
from app.models.schemas import CADPlan, DesignBrief, ModificationPlan


class PlannerStub:
    def __init__(self, plan: CADPlan | None = None, error: Exception | None = None):
        self.plan = plan
        self.error = error
        self.new_calls = 0
        self.modify_calls = 0

    async def plan_new(self, messages, **_kwargs):
        self.new_calls += 1
        if self.error:
            raise self.error
        return self.plan

    async def plan_modification(self, messages, current_code):
        self.modify_calls += 1
        if self.error:
            raise self.error
        return ModificationPlan(
            description="将宽度改为 30 mm",
            modification_type="dimension_change",
            target_params={"width": 30},
        )


@pytest.mark.asyncio
async def test_solid_output_corrects_misclassified_profile_plan():
    service, _, _ = _planner(_cad_plan(
        part_type="profile_2d",
        dimensions={"length": 100, "width": 100, "height": 100},
        design_brief=DesignBrief(
            intent_summary="100 mm cube",
            artifact_type="profile_2d",
        ),
    ))

    result = await service.requirements_generation(
        "Create one 100 mm cube",
        output_formats=("step", "stl"),
    )

    assert result.part_type == "box"
    assert result.design_brief.artifact_type == "box"


@pytest.mark.asyncio
async def test_cube_intent_corrects_misclassified_cylinder_plan():
    service, _, _ = _planner(_cad_plan(
        part_type="cylinder",
        dimensions={"diameter": 100, "height": 100},
        features=["base_cylinder:diameter=100,height=100"],
        design_brief=DesignBrief(
            intent_summary="100 mm cube",
            artifact_type="cylinder",
        ),
    ))

    result = await service.requirements_generation(
        "Create one 100 mm cube",
        output_formats=("step", "stl"),
    )

    assert result.part_type == "box"
    assert result.dimensions == {"length": 100.0, "width": 100.0, "height": 100.0}
    assert result.design_brief.artifact_type == "box"


@pytest.mark.asyncio
async def test_cube_intent_recovers_edge_from_user_text_when_model_omits_dimensions():
    service, _, _ = _planner(_cad_plan(
        part_type="custom",
        dimensions={},
        features=[],
        design_brief=DesignBrief(
            intent_summary="100 mm cube",
            artifact_type="custom",
        ),
    ))

    result = await service.requirements_generation(
        "生成边长 10cm 的正方体",
        output_formats=("step", "stl"),
    )

    assert result.part_type == "box"
    assert result.dimensions == {"length": 100.0, "width": 100.0, "height": 100.0}


@pytest.mark.asyncio
async def test_cube_intent_uses_objective_source_when_planning_context_is_appended():
    service, _, _ = _planner(_cad_plan(
        part_type="custom",
        dimensions={},
        features=[],
        design_brief=DesignBrief(intent_summary="100 mm cube", artifact_type="custom"),
    ))

    objective = (
        "生成边长 10cm 的正方体\n\n"
        "目标：生成边长 10cm 的正方体\n"
        "用途：\n"
        "尺寸来源类型：user_specification；来源：用户需求中指定的设计尺寸\n"
        "用户明确尺寸：生成边长 10cm 的正方体"
    )
    result = await service.requirements_generation(
        objective,
        source_objective="生成边长 10cm 的正方体",
        output_formats=("step", "stl"),
    )

    assert result.dimensions == {"length": 100.0, "width": 100.0, "height": 100.0}


@pytest.mark.asyncio
async def test_explicit_dxf_request_keeps_profile_plan():
    service, _, _ = _planner(_cad_plan(
        part_type="profile_2d",
        dimensions={"length": 100, "width": 50, "height": 2},
        design_brief=DesignBrief(
            intent_summary="DXF profile",
            artifact_type="profile_2d",
        ),
    ))

    result = await service.requirements_generation(
        "Create a DXF profile",
        output_formats=("dxf",),
    )

    assert result.part_type == "profile_2d"


class DecomposerStub:
    def __init__(self, result: BuildPlan):
        self.result = result
        self.calls = 0

    async def decompose(self, plan, *, allow_fallback=True):
        self.calls += 1
        assert allow_fallback is False
        return self.result


class AssemblyPlannerStub:
    def __init__(self, result: AssemblyPlan):
        self.result = result
        self.calls = 0

    async def plan_assembly(self, plan, *, allow_fallback=True):
        self.calls += 1
        assert allow_fallback is False
        return self.result


def _cad_plan(**overrides):
    values = {
        "description": "20 x 10 x 4 mm 安装支架",
        "part_type": "bracket",
        "dimensions": {"length": 20, "width": 10, "height": 4},
        "features": ["两个安装孔"],
        "constraints": [],
        "modeling_hint": "extrude_cut",
        "design_brief": DesignBrief(
            intent_summary="创建安装支架",
            artifact_type="bracket",
        ),
    }
    values.update(overrides)
    return CADPlan(**values)


def _planner(plan):
    decomposer = DecomposerStub(
        BuildPlan(
            steps=[BuildStep(BuildPhase.BASE, "创建基础实体")],
            complexity="simple",
        )
    )
    assembly = AssemblyPlannerStub(
        AssemblyPlan(parts=[], assembly_description="unused")
    )
    return DurableAgentPlanner(
        planner=PlannerStub(plan),
        decomposer=decomposer,
        assembly_planner=assembly,
    ), decomposer, assembly


@pytest.mark.parametrize('native', [False, True])
def test_long_valid_requirement_summary_does_not_overflow_the_display_label(native):
    summary = '外壳尺寸与制造条件。' * 35
    plan = _cad_plan(design_brief=DesignBrief(intent_summary=summary,artifact_type='bracket'))
    service, _, _ = _planner(plan)
    result = (service.compose_freecad_generation(summary, plan) if native else
              service.compose_generation(summary, plan, decomposition=None))
    assert len(result.affected_objects[0].label) <= 240
    assert result.objective == summary
    assert result.design_brief.intent_summary == summary


@pytest.mark.asyncio
async def test_simple_known_part_skips_decomposer_and_source_generation():
    service, decomposer, assembly = _planner(_cad_plan())

    result = await service.plan_generation(
        "创建 20 x 10 x 4 mm 安装支架",
        output_formats=("step", "stl"),
    )

    assert result.model_kind == "simple"
    assert len(result.steps) == 1
    assert result.steps[0].output_formats == ("step", "stl")
    assert decomposer.calls == 0
    assert assembly.calls == 0
    assert not hasattr(service, "code_gen")
    assert not hasattr(service, "retriever")


@pytest.mark.asyncio
async def test_complex_2d_profile_never_becomes_a_freecad_solid_plan():
    from app.agent.durable_plan import normalize_agent_plan_backend

    service, decomposer, _ = _planner(_cad_plan(
        part_type="profile_2d",
        features=["80x40 outline", "central diameter 8 hole", "dimension annotations"],
        constraints=["millimetres", "closed outer contour", "cutting profile"],
    ))
    result = await service.plan_generation("DXF 80x40 with central diameter 8 hole")
    normalized = normalize_agent_plan_backend(
        operation="generate", request_modeling_backend="auto", plan_candidate=result,
    )
    assert normalized.model_kind == "profile_2d"
    assert normalized.modeling_backend == "cadquery"
    assert normalized.modeling_strategy == "profile_2d"
    assert len(normalized.steps) == 1
    assert normalized.steps[0].output_formats == ("dxf",)
    assert decomposer.calls == 0


@pytest.mark.asyncio
async def test_complex_part_maps_ordered_build_plan_without_code():
    plan = _cad_plan(
        part_type="custom",
        features=["壳体", "安装柱", "散热筋"],
    )
    decomposer = DecomposerStub(
        BuildPlan(
            steps=[
                BuildStep(BuildPhase.BASE, "创建基础壳体"),
                BuildStep(BuildPhase.PRIMARY, "抽壳并添加安装柱"),
                BuildStep(BuildPhase.SECONDARY, "添加散热筋"),
            ],
            complexity="complex",
        )
    )
    service = DurableAgentPlanner(
        planner=PlannerStub(plan),
        decomposer=decomposer,
        assembly_planner=AssemblyPlannerStub(
            AssemblyPlan(parts=[], assembly_description="unused")
        ),
    )

    result = await service.plan_generation("创建复杂壳体")

    assert result.model_kind == "complex"
    assert [step.step_key for step in result.steps] == [
        "model-01-base",
        "model-02-primary",
        "model-03-secondary",
    ]
    assert result.steps[1].depends_on == ("model-01-base",)
    assert result.steps[2].depends_on == ("model-02-primary",)
    assert result.steps[-1].output_formats == ("step", "stl")
    assert decomposer.calls == 1


def test_freecad_complex_requirements_compose_one_atomic_model_step():
    plan = _cad_plan(
        part_type="plate",
        features=["base plate", "center hole", "edge fillet"],
    )
    service, decomposer, assembly = _planner(plan)

    result = service.compose_freecad_generation(
        "Create a plate with a hole and fillet",
        plan,
        output_formats=("step", "stl"),
    )

    assert result.model_kind == "simple"
    assert result.modeling_strategy == "freecad_operations"
    assert len(result.steps) == 1
    assert result.steps[0].step_key == "model-main"
    assert result.steps[0].output_formats == ("step", "stl")
    assert decomposer.calls == 0
    assert assembly.calls == 0


@pytest.mark.asyncio
async def test_assembly_maps_parts_and_final_combine_step():
    plan = _cad_plan(part_type="assembly", features=["壳体", "轴"])
    assembly = AssemblyPlannerStub(
        AssemblyPlan(
            assembly_description="壳体与轴装配",
            parts=[
                AssemblyPart(name="housing", description="生成壳体"),
                AssemblyPart(name="shaft", description="生成轴"),
            ],
        )
    )
    service = DurableAgentPlanner(
        planner=PlannerStub(plan),
        decomposer=DecomposerStub(
            BuildPlan(steps=[], complexity="complex")
        ),
        assembly_planner=assembly,
    )

    result = await service.plan_generation("创建壳体与轴装配")

    assert result.model_kind == "assembly"
    assert [item.object_id for item in result.affected_objects] == [
        "part-01",
        "part-02",
    ]
    assert [step.kind for step in result.steps] == [
        "assembly_part",
        "assembly_part",
        "assembly_combine",
    ]
    assert result.steps[-1].depends_on == ("part-01", "part-02")
    assert result.steps[0].part_name == "housing"
    assert result.steps[0].part_position == (0.0, 0.0, 0.0)
    assert assembly.calls == 1


@pytest.mark.asyncio
async def test_blocking_design_question_requires_confirmation():
    plan = _cad_plan(
        design_brief=DesignBrief(
            intent_summary="创建夹具",
            artifact_type="fixture",
            open_questions=["必须先确认桌面厚度，否则无法安全默认"],
        )
    )
    service, _, _ = _planner(plan)

    result = await service.plan_generation("创建桌面夹具")

    assert result.confirmation_policy is ConfirmationPolicy.REQUIRED
    assert "必须先确认" in result.confirmation_reason


@pytest.mark.asyncio
async def test_provider_failure_propagates_without_fallback_plan():
    error = RuntimeError("provider unavailable")
    service = DurableAgentPlanner(
        planner=PlannerStub(error=error),
        decomposer=DecomposerStub(BuildPlan(steps=[], complexity="simple")),
        assembly_planner=AssemblyPlannerStub(
            AssemblyPlan(parts=[], assembly_description="unused")
        ),
    )

    with pytest.raises(RuntimeError, match="provider unavailable"):
        await service.plan_generation("创建支架")


@pytest.mark.asyncio
async def test_modification_plan_requires_confirmation_and_base_revision():
    service = DurableAgentPlanner(
        planner=PlannerStub(),
        decomposer=DecomposerStub(BuildPlan(steps=[], complexity="simple")),
        assembly_planner=AssemblyPlannerStub(
            AssemblyPlan(parts=[], assembly_description="unused")
        ),
    )
    base = uuid4()

    result = await service.plan_modification(
        "width = 20",
        "将宽度改为 30 mm",
        expected_base_revision_id=base,
    )

    assert result.operation == "modify"
    assert result.expected_base_revision_id == base
    assert result.confirmation_policy is ConfirmationPolicy.REQUIRED
    assert result.steps[0].kind == "modify"


@pytest.mark.asyncio
async def test_floor_plan_aliases_preserve_drawing_axes_and_do_not_require_height():
    from app.domain.requirement_basis import has_2d_output_intent
    from app.models.schemas import DesignQuestion

    assert has_2d_output_intent("建筑平面图")
    assert has_2d_output_intent("三视图，含高度尺寸")
    assert not has_2d_output_intent("不要二维，只输出 STEP")
    assert not has_2d_output_intent("根据建筑平面图生成三维实体")
    assert not has_2d_output_intent("根据二维平面图生成一个三维模型")
    assert not has_2d_output_intent("按三视图建模，导出 STEP")
    assert has_2d_output_intent("画一张不要家具的二维平面图")
    from app.domain.requirement_basis import generation_formats
    assert generation_formats(("step",),"建筑平面图") == ("step",)
    assert generation_formats(("step","stl"),"建筑设计",[{"answer":"只需二维平面图"}]) == ("dxf",)
    for width,depth in (("envelope_width_mm","envelope_depth_mm"), ("overall_width_mm","overall_depth_mm"),
                        ("overall_width","overall_depth")):
        service,_,_ = _planner(_cad_plan(part_type="profile_2d", dimensions={width:8000,depth:7200}))
        plan = await service.requirements_generation("CAD二维平面图，1∶50，单位米", output_formats=("step","stl"))
        assert plan.part_type == "profile_2d"
        assert plan.dimensions == {width:8000,depth:7200,"x":8000,"y":7200,"scale_denominator":50,"dimension_unit_mm":1000}
    service,_,_ = _planner(_cad_plan(part_type="profile_2d", dimensions={"overall_width":8000}))
    assert isinstance(await service.requirements_generation("建筑平面图", output_formats=("dxf",)), DesignQuestion)


def test_drawing_blockers_require_an_answer_and_preserve_approval_only_plans():
    from app.domain.requirement_basis import blocking_design_question
    from app.agent.durable_planner import _drawing_dimensions
    from app.domain.requirement_basis import RequirementBasisV1, missing_drawing_reference
    from app.workflows.handlers.planning import site_area_question

    basis = RequirementBasisV1(target="防护户型图", source_kind="reference",
                               source_reference="户型图", dimensions="文件里面有明细")
    assert missing_drawing_reference(basis.target,basis,[])
    assert missing_drawing_reference("按照附件精确复原户型图，墙厚200毫米",None,[])
    assert not missing_drawing_reference(basis.target,basis,[{"answer":"只做概念方案"}])
    assert blocking_design_question(["必须确认净长和隔板厚度后才能执行"], needs_answer=True)
    flat = _cad_plan(part_type="profile_2d",dimensions={"overall_width_mm":6500,"overall_depth_mm":5300})
    assert _drawing_dimensions(flat, "单位米，画一层平面图，不需要二层平面图，不要三视图，改成单位毫米") is None
    assert flat.dimensions["dimension_unit_mm"] == 1
    assert not missing_drawing_reference(basis.target,basis,[{"answer":"面宽8300mm，进深6900mm"}])
    assert blocking_design_question(["必须确认执行计划"], needs_answer=True) is None
    assert blocking_design_question(["可选颜色", "必须确认：净长是多少？"], needs_answer=True)
    assert site_area_question("地块约 600㎡", [{"answer":"南北70米长，东西11米宽"}])
    assert not site_area_question("地块约 600㎡", [{"answer":"南北60米长，东西10米宽"}])
    plan = _cad_plan(part_type="profile_2d", dimensions={"length":240,"width":160,"height":200,
        "left_length":140,"right_length":100,"divider_thickness":5})
    assert "245" in _drawing_dimensions(plan, "正视图、侧视图、俯视图").question
    assert plan.dimensions["left_length"] == 140
    aliases = _cad_plan(part_type="profile_2d",dimensions={k+"_mm":v for k,v in plan.dimensions.items()})
    assert "245" in _drawing_dimensions(aliases, "三视图").question
    plan.dimensions["left_length"] = 135
    assert _drawing_dimensions(plan, "三视图") is None
    assert (plan.dimensions["front_y"],plan.dimensions["side_x"],plan.dimensions["top_x"]) == (200,160,240)


@pytest.mark.asyncio
async def test_ambiguous_floor_proposal_asks_then_uses_confirmed_profile_without_solid_schema():
    from types import SimpleNamespace
    from app.agent.planner import Planner
    from app.models.schemas import DesignQuestion
    from app.workflows.handlers.planning import requirements_sources
    from tests.test_freecad_agent_tools import call, ProviderTurns

    objective = "帮我根据公馆设计一份 CAD"
    request = SimpleNamespace(objective=objective, operation_context=None, operation="generate",
                              modeling_backend="auto", output_formats=("step","stl"))
    planner = Planner()
    proposal = {"description":"建筑平面", "part_type":"2d_floor_plan", "features":[],
                "dimensions":{"envelope_width_mm":8100,"envelope_depth_mm":6600}}
    planner._client = ProviderTurns(*[[call("submit_cad_plan",proposal,str(i))] for i in range(2)])
    options = dict(require_acceptance=True, acceptance_version="engineering-acceptance.v2")
    plan = await planner.plan_new([{"role":"user","content":objective}],
                                  requirement_sources=requirements_sources(request), **options)
    assert isinstance(plan,DesignQuestion) and "DXF" in plan.question
    answers = [{"question":plan.question, "answer":"只需二维 DXF"}]
    sources = requirements_sources(request,answers)
    assert all(row["acceptance_domain"]=="profile" for row in sources)
    plan = await planner.plan_new([{"role":"user","content":objective+"，只需二维 DXF"}],
                                  requirement_sources=sources, **options)
    assert plan.part_type == "profile_2d"
    sent = planner._client.requests[-1]
    system = sent["messages"][0]["content"]
    assert "ask_design_question" in system and "submit_cad_plan" in system
    assert "user revisions" in system and "unspecified details" in system
    tools = sent["tools"]
    assert "ask_design_question" in {t["function"]["name"] for t in tools}
    assert set(tools[0]["function"]["parameters"]["$defs"]) == {"DesignBrief"}
