"""Regression cases for prompt text, request routing and provider tools."""
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jsonschema
import pytest

from app.agent.assembly_planner import ASSEMBLY_DECOMPOSE_PROMPT, AssemblyPlan
from app.agent.code_gen import CodeGenerator
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.durable_repair import DurableRepairSourceGenerator, decide_repair
from app.agent.multi_step import DECOMPOSE_PROMPT, parse_build_plan
from app.agent.planner import _planning_format
from app.agent.prompts import CODEGEN_SYSTEM_PROMPT, PLANNER_LEGACY_JSON_FORMAT
from app.domain.requirement_basis import drawing_checks, generation_formats, missing_drawing_reference
from app.freecad.contracts import FreeCADPlanningError
from app.freecad.operation_generator import FreeCADOperationGenerator
from app.models.schemas import CADPlan, ModificationPlan
from app.validation.vision_validator import VisionValidator
from tests.test_freecad_agent_tools import ProviderTurns, call


@pytest.mark.parametrize("text,two_d", [
    ("做一个三维盒子，不画二维图", False),
    ("只需二维图，禁止输出 STEP", True),
    ("做一个 3D 壳体，参考二维图纸", False),
    ("二维图转三维", False),
    ("根据二维图纸制作零件的三维模型", False),
    ("做一个三维模型的三视图", True),
    ("画一张不要家具的二维平面图", True),
])
def test_formats_follow_delivery_not_reference_or_exclusion(text, two_d):
    defaults = ("step", "stl")
    assert generation_formats(defaults, text) == (("dxf",) if two_d else defaults)
    assert generation_formats(("step",), text) == ("step",)


@pytest.mark.parametrize("change,checks", [
    ("不画门窗", []),
    ("删除所有的门窗", []),
    ("不再需要门和窗", []),
    ("不要删除门窗", ["door", "window"]),
    ("删掉窗，门保留", ["door"]),
    ("不要门，窗保留", ["window"]),
    ("删除门窗和房名，恢复窗户", ["window"]),
])
def test_annotation_withdrawal_is_scoped(change, checks):
    assert drawing_checks("平面图，要求门窗。\n" + change) == checks


def test_reference_and_concept_consent_are_distinct():
    objective = "按附件精确还原平面图"
    for answer in ("不能自行假设", "门宽1米，窗宽1.2米，面宽和进深见附件", "面宽6米，面宽改为8米"):
        assert missing_drawing_reference(objective, None, [{"answer": answer}])
    assert not missing_drawing_reference(objective, None, [{"answer": "可自行假设，按概念设计"}])
    assert not missing_drawing_reference(objective, None, [{"answer": "面宽8米，进深6米"}])


@pytest.mark.parametrize("model", [CADPlan, ModificationPlan])
@pytest.mark.parametrize("version", ["engineering-acceptance.v1", "engineering-acceptance.v2"])
def test_tool_preserves_nested_references_without_requesting_server_owned_fields(model, version):
    schema = _planning_format(model, "submit", True, version)["tools"][0]["function"]["parameters"]
    jsonschema.Draft202012Validator.check_schema(schema)
    definitions = schema.pop("$defs")
    visited = set()

    def walk(value):
        for name in re.findall(r'"\#/\$defs/([^"/]+)"', json.dumps(value)):
            if name not in visited:
                visited.add(name)
                walk(definitions[name])

    walk(schema)
    assert visited == set(definitions)
    contract = definitions["AcceptanceContractV2" if version.endswith("v2") else "AcceptanceContract"]
    assert "objective" not in contract["required"]
    assert "checks" in contract["required"]
    assert "confirmed_inputs" not in str(definitions) + str(schema)
    if version.endswith("v2"):
        assert "source_context" not in contract["properties"]
        assert "AcceptanceContract" not in definitions
        assert "hole_through" in definitions["AcceptanceCheckV2"]["properties"]["kind"]["enum"]


def test_prompt_examples_match_their_consumers():
    plan = CADPlan.model_validate_json(PLANNER_LEGACY_JSON_FORMAT[PLANNER_LEGACY_JSON_FORMAT.index("{"):])
    assert plan.dimensions["wall_thickness"] == plan.design_brief.critical_dimensions[0].value
    assert parse_build_plan(DECOMPOSE_PROMPT[DECOMPOSE_PROMPT.index("{"):], "stop").steps
    example = AssemblyPlan.model_validate_json(ASSEMBLY_DECOMPOSE_PROMPT[ASSEMBLY_DECOMPOSE_PROMPT.index("{"):])
    assert len(example.parts) == len({p.name for p in example.parts}) == 2


def test_preserve_precision_and_avoid_unrequested_features():
    prompt = CODEGEN_SYSTEM_PROMPT.format(examples="")
    assert "只在授权范围内简化" in prompt and "齿形" in prompt and "螺纹" in prompt
    assert "40%" not in prompt and "圆角**: 仅按要求添加" in prompt


def provider(content):
    client = AsyncMock()
    client.chat.completions.create.return_value = SimpleNamespace(choices=[
        SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))
    ])
    return client


@pytest.mark.asyncio
async def test_kernel_failure_does_not_advise_removing_user_fillet():
    gen = CodeGenerator()
    gen._client = provider("result = corrected")
    failure = dict(category="cad_kernel", error_code="cad_kernel_error", runtime_error_type="ValueError",
                   error_message="BRep_API: command not done. 保留 R5 圆角。")
    decision = decide_repair(**failure, repair_count=0, seen_signatures=())
    service = DurableRepairSourceGenerator(code_generator=gen, provenance_reader=lambda: {"model": "offline"})
    await service.repair(source_code="result = body.edges().fillet(5)", failure=failure, decision=decision)
    text = str(gen._client.chat.completions.create.await_args.kwargs["messages"])
    assert "保留 R5" in text and "等效构造" in text
    assert all(bad not in text for bad in ("直接删掉 fillet", "25%", "remove_or_reduce_refinement", "simplify_failed_feature"))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{"confidence": 1}, {"is_match": False, "confidence": 0.6},
                                    {"is_match": True, "confidence": 0.1}, {"is_match": "false", "confidence": 1}])
async def test_legacy_visual_ambiguity_does_not_trigger_fusion_or_pass(tmp_path, reply):
    path = tmp_path / "image.png"
    path.write_bytes(b"synthetic")
    judge = VisionValidator()
    judge._client = provider(json.dumps(reply))
    judgment = await judge.validate("独立装配件", [path] * 4, "")
    assert judgment.is_match is None
    text = str(judge._client.chat.completions.create.await_args.kwargs["messages"])
    assert "独立装配件可分离" in text and "不能有分离的部分" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [
    dict(constraint_context=dict(resource_policy={"max_tool_calls": 3, "max_rejections": 2})),
    dict(profile_context={"kind": "profile"}), dict(cut_context={"kind": "cut"}),
])
async def test_scoped_repair_clarification_protocol(context):
    client = provider(json.dumps({"error": "needs_clarification: 请确认基准面。"}))
    generator = FreeCADOperationGenerator(client=client, provenance_reader=lambda: {"model": "offline"})
    with pytest.raises(FreeCADPlanningError) as err:
        await generator._complete(user_payload={"task": "repair"}, generator_kind="freecad_operations",
                                  output_formats=("step",), **context)
    assert err.value.code == "engineering_input_required"
    assert "needs_clarification:" in client.chat.completions.create.await_args.kwargs["messages"][0]["content"]


@pytest.mark.asyncio
async def test_selected_edit_inspection_and_retry_agree_on_authorized_tools():
    state = dict(objects=[dict(name="Pad", type_id="PartDesign::Pad", properties={"Length": 10})],
                 root_objects=["Pad"], selection_context={"features": [{"kernel_name": "Pad"}]})
    modification = ModificationPlan(description="修改选中的拉伸量", modification_type="dimension_change")
    plan = DurableAgentPlanner().compose_modification(
        "选中的拉伸量改为20mm", modification, expected_base_revision_id=uuid4(), output_formats=("step",),
    )
    proposal = dict(document_name="Model", operations=[
        dict(op_id="set-length", action="property.set", args=dict(object="Pad", property="Length", value=20, unit="mm")),
        dict(op_id="export", action="document.export", args=dict(formats=["fcstd", "step"], basename="model")),
    ])
    client = ProviderTurns(
        [call("freecad_inspect", {"objects": ["Pad"], "fields": ["properties"]}, "read")],
        [call("freecad_execute", {"operations": [{"action": "api.execute"}]}, "bad")],
        [call("freecad_execute", proposal, "ok")],
    )
    result = await FreeCADOperationGenerator(client=client, provenance_reader=lambda: {"model": "offline"}).generate(
        plan=plan, requirements=modification.model_dump(mode="json"), base_state=state, output_formats=("step",))
    assert len(client.requests) == 3
    for request in client.requests:
        assert "freecad_execute_api" not in str(request["tools"]) + str(request["messages"])
        assert "omit objects" in request["messages"][0]["content"]
    assert result.operation_plan.operations[-1].args.get("objects") is None
