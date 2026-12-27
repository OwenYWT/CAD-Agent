"""The chat option changes verification work, never CAD authority or source history."""
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.agent.durable_planner import DurableAgentPlanner
from app.agent.requirements import plan_requirements
from app.execution.canonical import canonical_sha256
from app.models.schemas import DesignQuestion
from app.models.workflow_requests import McadAgentWorkflowV2Request
from app.services.artifact_commit import CandidateSealVerificationError, verify_design_selection
from app.services.operation_resolution import RevisionSourceInventory, TrustedBaseSource, resolve_browser_submission
from app.services.task_retry import retry_input
from app.workflows.handlers import planning
from tests.test_versioned_design import proposals, provider, request


def chat(text="板宽50mm", *, enabled=False, modify=False):
    task = request(text)
    base = task.expected_base_revision_id
    source = TrustedBaseSource("fcstd_artifact", uuid4(), "a"*64)
    resolution = resolve_browser_submission(
        requested_operation="modify" if modify else "generate", rule="explicit_ui_intent", panel_id="main",
        base_revision_id=base, inventory=RevisionSourceInventory(fcstd=(source,) if modify else ()),
        browser_code=None, acceptance_enabled=enabled,
    )
    return McadAgentWorkflowV2Request.model_validate({
        **task.temporal_payload(), "operation": resolution.operation, "modeling_backend": resolution.modeling_backend,
        "operation_context": resolution.operation_context,
    })


def test_mode_is_strict_and_frozen_across_hashes_and_retries():
    task = chat()
    payload = task.temporal_payload()
    assert payload["operation_context"]["acceptance_enabled"] is False
    snapshot = dict(status="failed", kind="mcad.agent.v2.generate", project_id=task.project_id, request_payload=payload)
    assert not retry_input(snapshot)["operation_context"].acceptance_enabled
    original = canonical_sha256(payload)
    payload["operation_context"].pop("acceptance_enabled")
    legacy = McadAgentWorkflowV2Request.model_validate(payload)
    assert legacy.operation_context.acceptance_enabled and legacy.temporal_payload() == payload
    assert canonical_sha256(payload) != original
    payload["operation_context"]["acceptance_enabled"] = "false"
    with pytest.raises(ValueError):
        McadAgentWorkflowV2Request.model_validate(payload)


def test_opt_out_cannot_override_an_independent_draft_or_an_api_request():
    payload = chat().temporal_payload()
    with pytest.raises(ValueError, match="继续验收草稿"):
        McadAgentWorkflowV2Request.model_validate({**payload, "review_draft_event_id": uuid4()})
    payload["operation_context"].update(source_channel="rest", rule="explicit_rest_operation")
    with pytest.raises(ValueError, match="仅对话提交"):
        McadAgentWorkflowV2Request.model_validate(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_chat_option_through_plan_and_gate_policy(monkeypatch, enabled):
    @asynccontextmanager
    async def transaction(*args):
        yield None

    async def complete(*args, **kwargs):
        return kwargs["result"]

    monkeypatch.setattr(planning, "tenant_transaction", transaction)
    monkeypatch.setattr(planning, "_stored_agent_step_result", AsyncMock(return_value=None))
    monkeypatch.setattr(planning, "_start_agent_logical_step", AsyncMock(return_value=uuid4()))
    monkeypatch.setattr(planning, "_complete_agent_logical_step", complete)
    monkeypatch.setattr(planning, "_fail_agent_logical_step", AsyncMock())
    task = chat(enabled=enabled)
    turns = proposals()
    planner = provider(*(turns if enabled else [turns[1]]))
    save = AsyncMock()
    requirements, _ = await plan_requirements(planner, task, [], save_draft=save)
    assert len(planner._client.requests) == (3 if enabled else 1)
    assert save.await_count == int(enabled)
    result = await planning.agent_plan({
        **task.temporal_payload(), "requirements": requirements.model_dump(mode="json"),
        "backend_policy_v1": True, "validation_repair_v2": True, "solid_count_policy_v2": True,
    }, durable_planner=DurableAgentPlanner(planner=planner))
    plan = result["plan"]
    brief = plan["design_brief"]
    assert bool(brief.get("acceptance")) == enabled
    assert brief["design_state"]["active"][0]["values_mm"] == {"width": 50}
    gates = plan["validation_policy"]
    assert gates["geometry"]["mode"] == gates["artifact_integrity"]["mode"] == "required"
    if enabled:
        assert gates["visual"]["mode"] == "required" and gates["dfm"]["mode"] != "disabled"
    else:
        assert all(gates[key] == {"mode": "disabled", "repair_budget": 0} for key in ("visual", "dfm"))
        assert not brief["acceptance_criteria"]
        assert {item["evidence"] for item in brief["design_state"]["obligations"].values()} == {"unverified"}


@pytest.mark.asyncio
async def test_design_only_preserves_edits_and_later_acceptance_rebuilds_checks():
    initial = chat()
    original, _ = await plan_requirements(provider(proposals()[1]), initial, [])
    prev = original.design_brief.design_state
    for text, width, enabled in [("再加宽到六厘米", 60, False), ("撤销刚才的加宽，其他都不改", 50, True)]:
        steps = proposals(width, text=text, source=f"t{len(prev.inputs) + 1}")
        updated, _ = await plan_requirements(provider(*(steps if enabled else [steps[1]])),
                                             chat(text, modify=True, enabled=enabled), [], previous=prev)
        assert updated.design_state.active[0].values_mm == {"width": width}
        assert updated.design_state.retired[-1] == prev.active[0]
        assert updated.design_state.inputs[:-1] == prev.inputs
        assert bool(updated.acceptance) is enabled
        prev = updated.design_state
    assert updated.acceptance.checks[0].comparison.value == 50


@pytest.mark.asyncio
async def test_disabled_still_requires_sourced_design_and_allows_clarification():
    task = chat("请帮我做一块板")
    bad = proposals()[1]
    planner = provider(bad, ("ask_design_question", {"question": "多宽？"}))
    result, _ = await plan_requirements(planner, task, [])
    assert isinstance(result, DesignQuestion)
    assert "quote exact text" in planner._client.requests[-1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_disabled_does_not_waive_sealed_file_binding_or_certify_requirements():
    task = chat()
    req, _ = await plan_requirements(provider(proposals()[1]), task, [])
    brief = req.design_brief.model_dump(mode="json")
    files = [dict(format=fmt, sha256=fmt) for fmt in task.output_formats]
    manifest = {"id": "m", "manifest": {"outputs": files}}
    report = dict(outcome="passed", artifacts=files, expected_dimensions_mm={})
    row = dict(staging_manifest_id="m", gate="geometry", evidence=report, outcome="passed",
               evidence_hash=canonical_sha256(report))
    args = brief, task.expected_base_revision_id, [manifest]
    verify_design_selection(*args, [row], acceptance_enabled=False)
    with pytest.raises(CandidateSealVerificationError):
        verify_design_selection(*args, [row])
    with pytest.raises(CandidateSealVerificationError):
        verify_design_selection(*args, [], acceptance_enabled=False)
    manifest["manifest"]["outputs"] = [files[0], dict(files[1], sha256="changed")]
    with pytest.raises(CandidateSealVerificationError):
        verify_design_selection(*args, [row], acceptance_enabled=False)


@pytest.mark.asyncio
async def test_design_only_drawing_uses_previous_formats_as_history_and_checks_explicit_output():
    import json
    text = "保留板宽50mm，改交 SVG"
    base = uuid4()
    res = resolve_browser_submission(
        requested_operation="modify", rule="explicit_ui_intent", panel_id="drawing", base_revision_id=base,
        inventory=RevisionSourceInventory(cadquery=(TrustedBaseSource("agent_generated_source", uuid4(), "b"*64, "pass"),)),
        browser_code=None, acceptance_enabled=False)
    task = McadAgentWorkflowV2Request.model_validate({
        **request(text).temporal_payload(), "operation": "modify", "modeling_backend": "cadquery",
        "existing_code": res.existing_code, "expected_base_revision_id": base, "operation_context": res.operation_context})
    design = proposals(text=text, source="t2")[1]
    design[1].update(drawing_purpose="linework", output_formats=["svg"], part_type="profile_2d")
    planner = provider(design)
    args = dict(prior_edits=[("user", "画板宽50mm的轮廓")], base_formats=["dxf"])
    modification, formats = await plan_requirements(planner, task, [], **args)
    assert formats == modification.design_state.output_formats == ("svg",)
    prompt = json.loads(planner._client.requests[0]["messages"][1]["content"])
    assert prompt["supplied_formats"] == "auto" and prompt["prior_formats"] == ["dxf"]
    assert prompt["current_input_ids"] == ["t2"]
    with pytest.raises(ValueError, match="formats"):
        await plan_requirements(provider(design, design), task.model_copy(update={"output_formats": ("dxf",)}), [], **args)
