"""Exercise the provider boundary and the actual consumers with deterministic replies."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.exceptions import ApplicationError

from app.agent.code_gen import CodeGenerator
from app.agent.durable_planner import DurableAgentPlanner, _drawing_dimensions
from app.agent.durable_repair import DurableRepairSourceGenerator, decide_repair
from app.agent.planner import Planner
from app.contracts.acceptance_comparison import compare_measurement
from app.freecad.operation_compiler import compile_common_generation
from app.freecad.operation_generator import _modeling_requirements
from app.models.schemas import CADPlan, DesignQuestion
from app.validation.durable_visual import DurableVisualValidator, brief_with_verified_geometry
from app.validation.requirement_binding import extract_source_requirements
from app.workflows.agent_v2 import McadAgentWorkflowV2
from app.workflows.handlers.planning import (
    modification_acceptance_options, requirements_objective, requirements_sources, site_area_question,
)
from app.workflows.modeling import DurableModelingSourceGenerator
from tests.test_freecad_agent_tools import ProviderTurns, call


V2 = "engineering-acceptance.v2"


def inputs(text, *answers, formats=("step", "stl"), operation="generate"):
    request = SimpleNamespace(
        objective=text, operation=operation, operation_context=None,
        modeling_backend="auto", output_formats=formats,
    )
    turns = [dict(answer=answer, question="请补充设计要求。") for answer in answers]
    return request, requirements_objective(request, turns), requirements_sources(request, turns)


def provenance():
    return {"model": "test"}


def replies(*texts):
    client = AsyncMock()
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=text),
        )]) for text in texts
    ]
    return client


def messages(client):
    return [c.kwargs["messages"] for c in client.chat.completions.create.await_args_list]


async def new_plan(text, *answers, proposal, formats=("step", "stl"), correction=None):
    _, objective, sources = inputs(text, *answers, formats=formats)
    planner = Planner()
    turns = [[call("submit_cad_plan", proposal)]]
    if correction is not None:
        turns.append([call("submit_cad_plan", correction, "correction")])
    planner._client = ProviderTurns(*turns)
    service = DurableAgentPlanner(planner=planner)
    result = await service.requirements_generation(
        objective, source_objective=text, output_formats=formats, require_acceptance=True,
        acceptance_version=V2, requirement_sources=sources,
    )
    return service, result


@pytest.mark.asyncio
@pytest.mark.parametrize("part_type,dims", [
    ("plate", {"length": 100, "width": 50, "thickness": 8}),
    ("plate", {"width": 100, "height": 50, "depth": 8}),
    ("plate", {"width": 100, "depth": 50, "thickness": 8}),
    ("Plate", {"Length": 100, "Width": 50, "Thickness": 8}),
    ("BOX", {"length": 100, "width": 50, "height": 8}),
])
async def test_confirmed_width_is_used_in_compiled_sketch_despite_stale_proposal(part_type, dims):
    proposal = dict(description="矩形板", part_type=part_type, dimensions=dims)
    corrected = {key: 60 if value == 50 else value for key, value in dims.items()}
    service, cad = await new_plan("长100mm，宽50mm，厚8mm。", "宽度改为60mm。",
                                  proposal=proposal, correction={**proposal, "dimensions": corrected})
    assert 50 in dims.values()
    assert len(service.planner._client.requests) == 2
    execution = compile_common_generation(cad.model_dump(mode="json"), output_formats=("step",))
    rect = next(op.args["geometry"] for op in execution.operations if op.action == "sketch.add_geometry")
    assert (rect["width_mm"], rect["height_mm"]) == (100, 60)
    assert next(c.comparison.value for c in cad.design_brief.acceptance.checks if c.description == "width") == 60


@pytest.mark.asyncio
async def test_revised_dimension_is_unique_in_contract_and_modeling_input():
    text = "做一块长100mm、宽50mm、厚5mm的平板，含一个直径4mm的通孔。"
    proposal = dict(description="平板", part_type="plate", dimensions={"length": 100, "width": 70, "thickness": 8})
    service, cad = await new_plan(text, "只把宽度改为60mm。", "宽改成70mm，厚度改为8mm。", proposal=proposal)
    contract = cad.design_brief.acceptance
    assert text in contract.objective and "宽度改为60mm" in contract.objective
    plan = service.compose_freecad_generation(text, cad)
    payload = _modeling_requirements(cad.model_dump(mode="json"), plan.objective)
    for checks in (contract.model_dump(mode="json")["checks"], payload["acceptance"]["checks"]):
        widths = [c for c in checks if c["kind"] == "overall_dimension" and c["scope"]["axis"] == [0, 1, 0]]
        assert len(widths) == 1
        assert [compare_measurement(widths[0]["comparison"], [value], 1e-7)["outcome"]
                for value in (50, 60, 70)] == ["failed", "failed", "passed"]
    assert any(c.comparison.value == 100 for c in contract.checks)
    assert [c.comparison.value for c in contract.checks if c.kind == "hole_depth"] == [8]


@pytest.mark.parametrize("text,answer,expected", [
    ("宽度至少50mm。", "宽度改为60mm。", [("ge", 50), ("eq", 60)]),
    ("宽度50mm。", "不要把宽度改为60mm。", [("eq", 50)]),
    ("宽度50mm。", "孔宽改为6mm。", [("eq", 50), ("eq", 6)]),
    ("底板宽50mm，盖板宽40mm。", "盖板宽改为60mm。", [("eq", 50), ("eq", 60)]),
])
def test_revision_does_not_revoke_other_conditions(text, answer, expected):
    _, objective, sources = inputs(text, answer)
    result = extract_source_requirements(objective, requirement_sources=sources)
    assert [(c["op"], c.get("value", c.get("lower"))) for r in result["requirements"]
            if r["property"] == "width" for c in [r["comparison"]]] == expected


@pytest.mark.asyncio
async def test_component_scope_and_tolerance_questions_can_be_resolved():
    text = "左板宽50mm，右板宽60mm。"
    assembly = dict(description="左右两块板", part_type="assembly")
    _, question = await new_plan(text, "宽度改为70mm。", proposal=assembly)
    assert isinstance(question, DesignQuestion)
    _, cad = await new_plan(text, "宽度改为70mm。", "右板宽度改为70mm。", proposal=assembly)
    contract = cad.design_brief.acceptance
    assert not any(c.kind == "overall_dimension" for c in contract.checks)
    assert "左板宽50mm" in str(contract.verification_limits)
    assert "右板宽度改为70mm" in str(contract.verification_limits)
    text = "长100mm，宽50±0.1mm。"
    _, question = await new_plan(text, "宽度改为60mm。", proposal={"description": "板"})
    assert isinstance(question, DesignQuestion)
    _, cad = await new_plan(text, "宽度改为60mm。", "宽度改为60±0.1mm。", proposal={"description": "板"})
    widths = [c for c in cad.design_brief.acceptance.checks if c.description == "width"]
    assert len(widths) == 1 and widths[0].comparison.value == 60
    assert widths[0].comparison.tolerance_plus == 0.1


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", [("托架", "面板"), ("左板", "右板")])
async def test_supplemental_target_cannot_turn_an_old_component_size_into_global_extent(a, b):
    _, cad = await new_plan(
        f"{a}宽50mm，{b}宽60mm。", f"{b}宽度改为70mm。",
        proposal=dict(description="装配", part_type="assembly",
                      targets=[dict(dimension="y", quote=f"{b}宽60mm", value=60)]),
    )
    contract = cad.design_brief.acceptance
    assert not any(c.kind == "overall_dimension" for c in contract.checks)
    assert f"{a}宽50mm" in str(contract.verification_limits)
    assert f"{b}宽度改为70mm" in str(contract.verification_limits)


@pytest.mark.asyncio
async def test_conflicting_bound_and_unmarked_new_value_need_a_decision():
    for text, reply in (("宽度至少80mm。", "宽度改为60mm。"), ("宽50mm。", "宽度60mm。")):
        _, question = await new_plan(text, reply, proposal={"description": "板件"})
        assert isinstance(question, DesignQuestion)
    _, cad = await new_plan("宽50mm。", "宽度60mm。", "宽度改为65mm。", proposal={"description": "板件"})
    assert [c.comparison.value for c in cad.design_brief.acceptance.checks] == [65]


@pytest.mark.asyncio
async def test_dxf_edit_keeps_source_original_and_revision_without_model_invented_confirmation():
    original = "只把宽度改为50mm，禁止添加新孔。"
    revision = "只把宽度改为60mm，保留两条槽。"
    request, objective, sources = inputs(original, revision, formats=("dxf",), operation="modify")
    options = modification_acceptance_options(request, dict(
        engineering_acceptance_v1=True, acceptance_bindings_v2=True, all_3d_acceptance_v1=True,
    ), sources=sources, base_state=None)
    source = "import ezdxf\ndoc=ezdxf.new()"
    proposal = dict(description="调整轮廓", modification_type="dimension_change",
                    target_params={"width": 60}, new_features=["两条槽"], confirmed_inputs=["添加新孔"])
    planner = Planner()
    planner._client = replies(json.dumps(proposal))
    service = DurableAgentPlanner(planner=planner)
    modification = await service.requirements_modification(source, objective, **options)
    assert modification.acceptance is None and modification.confirmed_inputs == [revision]
    system = messages(planner._client)[0][0]["content"]
    assert source not in system
    assert json.loads(system[system.index("{"):system.rindex("}")+1])["modification_type"] == "dimension_change"
    plan = service.compose_modification(original, modification, expected_base_revision_id=uuid4(), output_formats=("dxf",))
    gen = CodeGenerator()
    gen._client = replies(source)
    model = DurableModelingSourceGenerator(retriever=AsyncMock(), code_generator=gen, provenance_reader=provenance)
    output = await model.generate_step_source(
        plan=plan, step=plan.steps[0], step_index=0, previous_source=None,
        requirements=dict(existing_code=source, modification_plan=modification.model_dump(mode="json")),
    )
    assert output.mode == "2d"
    system, user = [m["content"] for m in messages(gen._client)[0]]
    assert "ezdxf" in system and "show_object" not in system
    assert user.count(source) == 1 and user.count(original) == 1 and user.count(revision) == 1
    assert "60" in user and "两条槽" in user and "禁止添加新孔" in user
    assert revision in McadAgentWorkflowV2._design_repair_context(plan.temporal_payload())


@pytest.mark.asyncio
async def test_dxf_execution_retry_uses_workflow_revision_even_if_the_proposal_omits_it():
    original = "画二维平面图，门在西侧。"
    revision = "只将入户门移到东侧，禁止添加家具。"
    service, cad = await new_plan(
        original, revision, formats=("dxf",),
        proposal=dict(description="平面图", part_type="profile_2d", features=["入户门"],
                      dimensions=dict(envelope_width_mm=8000, envelope_depth_mm=6000, scale_denominator=100),
                      design_brief={"confirmed_inputs": ["改为南门"]}),
    )
    plan = service.compose_generation(original, cad, decomposition=None, output_formats=("dxf",))
    generator = CodeGenerator()
    source = "err()"  # The failed program may omit even the ezdxf import.
    generator._client = replies(source, "import ezdxf\ndoc=ezdxf.new()")
    model = DurableModelingSourceGenerator(retriever=AsyncMock(), code_generator=generator, provenance_reader=provenance)
    repair = DurableRepairSourceGenerator(code_generator=generator, provenance_reader=provenance)
    workflow = McadAgentWorkflowV2()
    workflow._engineering_acceptance_v1 = True

    async def activity(name, payload, **kwargs):
        if name == "agent_v2.generate_source":
            out = await model.generate_step_source(plan=plan, step=plan.steps[0], requirements=payload["requirements"],
                                                   previous_source=None, step_index=0)
            return dict(mode=out.mode, source_id="s", source_hash="h", source_code=out.source_code)
        if name == "agent_v2.execute_model":
            if payload["source_id"] == "s":
                raise ApplicationError("synthetic error", dict(
                    category="user_code", error_code="invalid_code", runtime_error_type="NameError",
                    error_message="err undefined"), type="agent_model_execution_failed")
            return {"status": "simulated"}
        assert name == "agent_v2.repair_source"
        failure = payload["failure"]
        decision = decide_repair(
            **{k: failure[k] for k in ("category", "error_code", "error_message", "runtime_error_type")},
            repair_count=0, seen_signatures=(),
        )
        out = await repair.repair(source_code=source, failure=failure, decision=decision)
        return dict(source_id="s2", source_hash="h2", source_code=out.source_code,
                    signature=decision.signature, repair_step_key="r1")

    workflow._activity = activity
    body = plan.temporal_payload()
    await workflow._model_step(
        request={"objective": original}, plan=body, candidate_build_id="test", step=body["steps"][0],
        step_index=3, plan_step_index=0, requirements=cad.model_dump(mode="json"),
    )
    requests = messages(generator._client)
    assert len(requests) == 2
    for request in requests:
        text = str(request)
        assert "ezdxf" in text and "CadQuery" not in text
        assert original in text and revision in text and "改为南门" not in text
        assert "scale_denominator=100.0 mm" not in text and "printable" not in text


@pytest.mark.parametrize("text,axes", [
    ("沿 X 长100，沿 Y 宽50", {"x": 100, "y": 50}),
    ("Y方向长100mm，X方向宽50mm", {"y": 100, "x": 50}),
    ("X长100mm，Y宽50mm", {"x": 100, "y": 50}),
    ("X轴长100mm，Y轴尺寸50mm", {}),
    ("长100mm，宽50mm", {}),
])
def test_drawing_orientation_requires_both_axes(text, axes):
    cad = CADPlan(description="垫片", part_type="profile_2d", dimensions={"length": 100, "width": 50}, features=[])
    assert _drawing_dimensions(cad, text) is None
    assert {k: v for k, v in cad.dimensions.items() if k in ("x", "y")} == axes


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["只把面宽改为9米，其他不变。", "请把面宽改为9米。", "调整面宽至9米。"])
async def test_drawing_revision_takes_precedence_over_original_and_room_spans(answer):
    _, cad = await new_plan(
        "平面图，面宽8米，进深6米。客厅面宽3米，进深4米。", answer, formats=("dxf",),
        proposal=dict(description="户型", part_type="profile_2d", features=[],
                      dimensions={"envelope_width_mm": 8000, "envelope_depth_mm": 6000}),
        correction=dict(description='按确认尺寸绘制', part_type='profile_2d', features=[],
                        dimensions={"envelope_width_mm": 9000, "envelope_depth_mm": 6000}),
    )
    assert (cad.dimensions["x"], cad.dimensions["y"]) == (9000, 6000)


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["地块面宽20米，进深30米。", "主卧，面宽3米，进深4米。", "客厅面宽3米，进深4米。"])
async def test_only_a_whole_building_can_set_the_floor_plan_envelope(other):
    _, cad = await new_plan(
        "平面图，房屋整体9×6米。" + other, formats=("dxf",),
        proposal=dict(description="户型", part_type="profile_2d", features=[],
                      dimensions={"envelope_width_mm": 9000, "envelope_depth_mm": 6000}),
    )
    assert (cad.dimensions["x"], cad.dimensions["y"]) == (9000, 6000)


@pytest.mark.asyncio
async def test_user_extents_survive_conflicting_proposal_and_unrelated_followup():
    _, cad = await new_plan(
        "平面图，面宽8米，进深7.2米。卧室面宽3米。", "入户门在东侧。", formats=("dxf",),
        proposal=dict(description="户型", part_type="profile_2d", features=[],
                      dimensions={"envelope_width_mm": 7800, "envelope_depth_mm": 7200}),
        correction=dict(description='按确认尺寸绘制', part_type='profile_2d', features=[],
                        dimensions={"envelope_width_mm": 8000, "envelope_depth_mm": 7200}),
    )
    assert cad.dimensions["x"] == cad.dimensions["envelope_width_mm"] == 8000
    assert next(c.value for c in cad.design_brief.critical_dimensions if c.name == "envelope_width_mm") == 8000
    original = "地块约600㎡，总平面图、一层平面图"
    answers = ["南北70米长，东西11米宽", "请把南北改为60米，东西改为10米", "停车靠西"]
    assert site_area_question(original, [{"answer": answers[i]} for i in (0, 2)])
    assert not site_area_question(original, [{"answer": a} for a in answers])
    for choice in ("以实际长宽为准", "以面积为准，按南北60米，东西10米绘制"):
        assert not site_area_question(original, [{"answer": answers[0]}, {"answer": choice}])
    _, cad = await new_plan(
        original, *answers, formats=("dxf",),
        proposal=dict(description="总平图与一层", part_type="profile_2d", features=[],
                      dimensions=dict(site_width=11000, site_depth=70000, floor_1_width=8000, floor_1_depth=12000)),
        correction=dict(description='按确认尺寸绘制', part_type='profile_2d', features=[],
                        dimensions=dict(site_width=10000, site_depth=60000, floor_1_width=8000, floor_1_depth=12000)),
    )
    assert cad.dimensions["site_x"] == cad.dimensions["site_width"] == 10000
    assert cad.dimensions["site_y"] == cad.dimensions["site_depth"] == 60000
    assert cad.dimensions["floor_1_x"] == 8000


@pytest.mark.asyncio
async def test_verified_geometry_projection_keeps_cancelled_engraving_in_judgment_and_repair(tmp_path):
    original = "做一块长100mm、宽50mm、厚5mm的平板，表面刻字 A。"
    revision = "只取消刻字，其余不变。"
    service, cad = await new_plan(original, revision, proposal=dict(
        description="平板", part_type="plate", dimensions={"length": 100, "width": 50, "thickness": 5}))
    plan = service.compose_freecad_generation(original, cad)
    brief = plan.design_brief.model_dump(mode="json")
    evidence = dict(
        schema_version="durable-geometry-report.v1", outcome="passed", artifact_kind="solid", dimension_tolerance=0.0,
        artifacts=[dict(role="model", filename="plate.step", format="step", sha256="0" * 64, size_bytes=1,
                        parseable=True, valid=True, bounds_mm=dict(x_min=0, x_max=100, y_min=0, y_max=50, z_min=0, z_max=5))],
        acceptance=dict(contract_sha256=plan.design_brief.acceptance.digest(), evidence=[
            dict(check_id=c["check_id"], outcome="passed", method="fixture", measured=[c["comparison"]["value"]])
            for c in brief["acceptance"]["checks"]]),
    )
    geometry = dict(id="offline", staging_manifest_id="synthetic", evidence=evidence)
    verified = brief_with_verified_geometry(brief, geometry, "synthetic")
    assert verified.get("verified_geometry")
    img = tmp_path / "fixture.png"
    img.write_bytes(b"synthetic")
    low = json.dumps(dict(is_match=False, confidence=0.3))
    generator = CodeGenerator()
    generator._client = replies("result = plate")
    vision = DurableVisualValidator(client=replies(low, low), provenance_reader=provenance, code_generator=generator)
    for item in (brief, verified):
        judgment, _ = await vision.judge(objective=original, design_brief=item, render_paths=(img,) * 4)
        assert judgment.is_match is None
        text = messages(vision.client)[-1][1]["content"][0]["text"]
        assert revision in text and original in text
    assert "acceptance" in verified
    context = McadAgentWorkflowV2._design_repair_context(plan.temporal_payload())
    await vision.repair(source_code="result = marked", issues=("仍有刻字",), suggestions=(), design_context=context)
    assert revision in messages(generator._client)[0][-1]["content"]
