from copy import deepcopy
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.exceptions import ApplicationError

from app.domain.design_state import DesignState
from app.execution.canonical import canonical_sha256
from app.freecad.agent_tools import tool_schemas
from app.freecad.contracts import FreeCADPlanningError
from app.freecad.operation_generator import FreeCADOperationGenerator
from app.freecad.parameter_probe import PROBE_KIND, PROBE_TOOL, ParameterProbe, ProbeSource, probe_targets
from app.workflows.handlers.parameter_probe import _observation
from tests.test_freecad_agent_tools import ProviderTurns, call
from tests.test_freecad_operation_generator import _plan, _provenance
from tests.test_native_feedback import plate


def state():
    value = plate()
    value["parameters"][0].update(label="Length", group="Data", minimum=1, maximum=100)
    return dict(value, schema_version="freecad-state.v2", document="Model", object_count=2, root_objects=["Stock"])


def query(**changes):
    update = {"parameter_id": "Dims.L", "value": 80, "unit": "mm", **changes}
    return {"cases": [{"updates": [update]}], "objects": ["Stock"]}


@pytest.mark.parametrize("invalid", [
    {"value": True}, {"value": "80"}, {"value": float("inf")}, {"value": 101},
    {"unit": "deg"}, {"parameter_id": "Stock.Fake"}, {"object_key": "unsafe"},
])
def test_only_typed_and_editable_in_range_variants(invalid):
    with pytest.raises(ValueError):
        ParameterProbe.model_validate(query(**invalid)).compile(state())


def test_single_upstream_parameter_grant_is_revision_bound_for_probes_and_writes():
    from app.freecad.selection import SelectionContextV1, SelectionError, freeze_selection
    from app.freecad.semantic_state import project_semantic_state
    from app.freecad.state_contract import compile_parameter_operation_plan
    base = state()
    base["parameters"].extend([dict(base["parameters"][0], id="Dims.W", property_name="W"),
                               dict(base["parameters"][0], id="Dims.A", property_name="A", editable=False)])
    revision = uuid4()
    projection = project_semantic_state(uuid4(), base, revision_id=revision)
    projection.update(revision_id=str(revision), fcstd={"artifact_id": str(uuid4())}, parameter_state_sha256="a"*64)
    selection = SelectionContextV1(revision_id=revision, state_version=1, feature_ids=[projection["features"][0]["id"]])
    def freeze(context):
        return freeze_selection(projection, context, revision_id=revision, state_version=1, objective="允许修改 Dims.L")
    base["selection_context"] = freeze(selection)
    assert "upstream_parameter_id" not in base["selection_context"]
    probe = ParameterProbe.model_validate(query())
    with pytest.raises(SelectionError):
        probe.compile(base)
    grant = selection.model_copy(update={"upstream_parameter_id":"Dims.L"})
    base["selection_context"] = freeze(grant)
    assert probe_targets(base) == ({"Dims.L":"mm"}, set())
    write = compile_parameter_operation_plan(base, {"parameter_updates":query()["cases"][0]["updates"]}, output_formats=("step",))
    assert probe.compile(base)[0][0] == write.operations[0].args
    with pytest.raises(SelectionError):
        ParameterProbe.model_validate(query(parameter_id="Dims.W")).compile(base)
    for change in ({"state_version":2}, {"upstream_parameter_id":"Dims.A"}, {"upstream_parameter_id":"Other.L"}):
        with pytest.raises(SelectionError):
            freeze(grant.model_copy(update=change))
    projection["features"][0]["dependencies"] = []
    with pytest.raises(SelectionError):
        freeze(grant)


def test_trial_targets_include_only_existing_native_dofs_and_preserve_authority():
    base = state()
    sketch = {"name":"Profile","type_id":"Sketcher::SketchObject",
              "inspection":{"constraints":{"items":[{"index":0,"type":"Radius","driving":True}]}}}
    link = {"name":"Link","type_id":"App::Link","instance":{"source":"Stock"}}
    base["objects"].extend([sketch,link])
    base["object_count"] = 4
    radius = dict(sketch="Profile",constraint_index=0,expected_type="Radius",value_mm=5)
    move = dict(object="Link", translation_mm=[10,0,0])
    def trial(*edits):
        return ParameterProbe.model_validate({"objects":["Stock","Link"],"cases":[{"updates":edits}]}).compile(base)
    units, kinds = probe_targets(base)
    assert kinds == {"sketch.set_constraint","assembly.place"}
    operations = trial(move, radius, query()["cases"][0]["updates"][0])[0]
    assert operations[0]["property"] == "L" and [op["action"] for op in operations[1:]] == [
        "assembly.place","sketch.set_constraint"]
    for edits in ([radius,radius], [dict(radius, expected_type="Distance")],
                  [dict(move, object="Stock")], [dict(action="api.execute", args={})]):
        with pytest.raises(ValueError):
            trial(*edits)
    base["selection_context"] = {"features":[{"kernel_name":"Profile"}]}
    units, kinds = probe_targets(base)
    assert units == {} and kinds == {"sketch.set_constraint"}
    schema = next(t["function"]["parameters"] for t in tool_schemas(has_document=True,
        probe_units=units, native_trials=kinds) if t["function"]["name"] == PROBE_TOOL)
    assert set(schema["$defs"]) == {"ProbeCase","SketchSetConstraintArgs"}
    assert trial(radius)[0][0]["action"] == "sketch.set_constraint"
    with pytest.raises(ValueError):
        trial(move)
    sketch["expressions"] = {"items":[{"property":"Constraints[0]","expression":"Dims.L / 2"}]}
    assert probe_targets(base) == ({}, set())
    with pytest.raises(ValueError):
        trial(radius)


def test_probes_are_scoped_and_do_not_leak_native_execution():
    with pytest.raises(ValueError, match="Duplicate probe cases"):
        ParameterProbe.model_validate(dict(query(), cases=[
            query(value=v)["cases"][0] for v in (80, 80.0)])).compile(state())
    selected = state()
    selected["selection_context"] = {"features": [{"kernel_name": "Stock"}]}
    assert probe_targets(selected) == ({}, set())
    probe = ParameterProbe.model_validate(query())
    with pytest.raises(ValueError, match="选择范围"):
        probe.compile(selected)
    selected["selection_context"]["features"][0]["kernel_name"] = "Dims"
    assert probe_targets(selected) == ({"Dims.L": "mm"}, set())
    assert probe.compile(selected)[0][0]["property"] == "L"
    selected["selection_context"]["topology_selector"] = {"feature": "f"}
    assert probe_targets(selected) == ({}, set())
    with pytest.raises(ValueError):
        probe.compile(selected)
    for options in ({"has_document": False}, {"has_document": True, "constraint_repair": True}):
        assert PROBE_TOOL not in [s["function"]["name"] for s in tool_schemas(**options, probe_units=probe_targets(state())[0])]
    for bad in (dict(query(), source="change"), dict(query(), cases=query()["cases"] * 5),
                dict(query(), objects=["Unknown"]), dict(query(), cases=query()["cases"] * 2)):
        with pytest.raises(ValueError):
            ParameterProbe.model_validate(bad).compile(state())


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,feedback', [(True, None), (False, None), (True, {'cases': []})])
async def test_current_procedure_reaches_model_without_replaying_retired_inputs(enabled, feedback):
    inputs = [{"id": "t1", "role": "user", "text": "previous 63 mm comparison"},
              {"id": "t2", "role": "user", "text": "Try 80 and 92. Deliver 80."},
              {"id": "t3", "role": "answer", "question": "Which dimension?", "text": "Length"}]
    claim = dict(condition="Length 80", source_id="t2", quote="Deliver 80.")
    design = DesignState(base_revision_id=str(uuid4()), inputs=inputs,
        active=[dict(id="size", part_id="plate", feature_id="length", **claim)],
        coverage={"size": ["length"]}, obligations={"length": dict(evidence="geometry", **claim)})
    plan = _plan()
    plan = plan.model_copy(update={"operation": "modify", "design_brief": plan.design_brief.model_copy(
        update={"intent_summary": "Length 80", "design_state": design})})
    available = enabled and feedback is None
    provider = ProviderTurns([call(PROBE_TOOL, query())]) if available else ProviderTurns(
        [call('freecad_inspect', dict(objects=['Stock'], fields=['geometry']))],
        [call('freecad_execute', dict(document_name='Model', operations=[
            dict(op_id='edit', action='property.set', args=dict(object='Dims', property='L', value='80.0 mm' if feedback else 80)),
            dict(op_id='export', action='document.export', args=dict(formats=['fcstd', 'step'])),
        ]))])
    generator = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)
    result = await generator.generate(plan=plan, requirements={"design_state": design.model_dump()},
        output_formats=("step",), base_state=state(), checkpoint_enabled=True, probe_enabled=enabled,
        probe_feedback=feedback)
    if not available:
        args = result.operation_plan.operations[0].args
        assert (args['expected_property_type'], args['unit'], args['value']) == ('App::PropertyLength', 'mm', 80)
    assert any(t['function']['name'] == PROBE_TOOL for t in provider.requests[0]['tools']) == available
    messages = provider.requests[0]["messages"]
    task = json.loads(messages[1]["content"])
    assert task["current_turn"] == inputs[1:]
    assert "previous 63" not in messages[1]["content"]
    assert "92" not in json.dumps(task["requirements"])
    assert task["agent_plan"]["objective"] == "Length 80"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"unit": "deg"}, {"parameter_id": "Stock.Placement.Base.x"}])
async def test_schema_rejection_recovers_without_mutation(invalid):
    provider = ProviderTurns([call(PROBE_TOOL, query(**invalid))], [call(PROBE_TOOL, query())])
    base = state()
    previous = deepcopy(base)
    generator = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)
    result = await generator._complete(user_payload={"task": "modify", "checkpoint_enabled": True},
        generator_kind="freecad_operations", output_formats=("step",), base_state=base, allow_probe=True)
    rejection = next(json.loads(m["content"]) for m in provider.requests[-1]["messages"] if m["role"] == "tool")
    assert rejection["executed"] is False and "unit mismatch" in rejection["error"]
    request = provider.requests[-1]
    assert "Correct freecad_probe_parameters" in request["messages"][-1]["content"]
    tool = next(t["function"] for t in request["tools"] if t["function"]["name"] == PROBE_TOOL)
    driver = tool["parameters"]["$defs"]["ProbeUpdate"]["properties"]["parameter_id"]
    assert driver["enum"] == ["Dims.L"] and '"Dims.L": "mm"' in driver["description"]
    many = {f"Obj{i}.L": "mm" for i in range(49)}
    tool = next(t["function"] for t in tool_schemas(has_document=True, probe_units=many)
                if t["function"]["name"] == PROBE_TOOL)
    driver = tool["parameters"]["$defs"]["ProbeUpdate"]["properties"]["parameter_id"]
    assert "enum" not in driver and "First 48" in driver["description"]
    assert result.generator_kind == PROBE_KIND and isinstance(result.operation_plan, ParameterProbe)
    assert base == previous and "tool_result" not in result.provenance


@pytest.mark.asyncio
@pytest.mark.parametrize("baseline", [None, dict(state(), parameters=[])])
async def test_trial_preconditions_explained_without_offering_a_tool(baseline):
    provider = ProviderTurns([call("freecad_discover", {"module": "Part", "symbol": "makeBox"})])
    generator = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)
    with pytest.raises(FreeCADPlanningError, match="tool-call budget exhausted"):
        await generator._complete(user_payload={"task": "modify" if baseline else "generate", "checkpoint_enabled": True},
            generator_kind="freecad_operations", output_formats=("step",), base_state=baseline,
            allow_probe=True, max_tool_calls=1)
    request = provider.requests[0]
    assert PROBE_TOOL not in [t["function"]["name"] for t in request["tools"]]
    hint = "no verified editable drivers" if baseline else "Parameter trials need a saved document"
    assert hint in request["messages"][0]["content"]


@pytest.mark.asyncio
async def test_probe_input_checks_catalog_identity_and_preserves_legacy_files(monkeypatch):
    from app.workflows.handlers import parameter_probe as handler
    revision = uuid4()
    source = ProbeSource(revision_id=revision, checkpoint_id=None, fcstd_sha256="a" * 64, request=query())
    request = SimpleNamespace(operation="modify", expected_base_revision_id=revision, operation_context=None)
    doc = state()
    monkeypatch.setattr(handler, "freecad_revision_artifact", AsyncMock(return_value={"sha256": source.fcstd_sha256}))
    monkeypatch.setattr(handler, "freecad_revision_state", AsyncMock(return_value=doc))
    assert (await handler._inputs(request, source, uuid4()))[2] is None
    catalog = dict(schema_version="native-topology.v1", fcstd_sha256="b" * 64, objects={}, uses=[])
    doc["native_topology"] = catalog
    with pytest.raises(ApplicationError, match="another FCStd"):
        await handler._inputs(request, source, uuid4())
    catalog["fcstd_sha256"] = source.fcstd_sha256
    assert (await handler._inputs(request, source, uuid4()))[2] == catalog


def test_observation_bound_to_source_base_index_and_targets():
    request = ParameterProbe.model_validate(query())
    source = ProbeSource(revision_id=uuid4(), checkpoint_id=None, fcstd_sha256="a" * 64, request=request)
    row = {"index": 0, "status": "observed",
           "measurements": [{"object": "Stock", "status": "unavailable"}]}
    raw = {"schema_version": "freecad-probe-result.v1", "fcstd_sha256": "a" * 64,
           "source_hash": "b" * 64, "cases": [row]}
    for wrong in ({"fcstd_sha256": "c" * 64}, {"source_hash": "c" * 64}, {"cases": []},
                  {"cases": [dict(row, index=1)]}, {"cases": [dict(row, measurements=[])]},
                  {"approved": True}, {"cases": [dict(row, status="failed", message="", error_code="wrong")]},
                  {"cases": [dict(row, minimum_distance_mm=0)]},
                  {"cases": [dict(row, interference_volume_mm3=0)]},
                  {"cases": [dict(row, measurements=[{"object": "Stock", "status": "measured"}])]}):
        with pytest.raises(ApplicationError):
            _observation({**raw, **wrong}, source, "b" * 64)
    obs = _observation(raw, source, "b" * 64)
    assert not obs["persisted"] and obs["engineering_validation"] == "pending"
    assert obs["cases"][0]["updates"] == query()["cases"][0]["updates"]
    assert "updates" not in raw["cases"][0]


def test_probe_keeps_a_turn_and_execution_budget_for_delivery():
    from app.workflows.handlers.native_generation import _can_offer_probe
    payload = dict(native_feedback_v1=True, checkpoint_enabled=True,
                   work_budget_policy=dict(max_checkpoint_turns=2, max_work_units=6),
                   work_accounting=dict(checkpoint_turns=1, work_units=2))
    assert _can_offer_probe(payload)
    assert not _can_offer_probe(dict(payload, work_accounting=dict(checkpoint_turns=2)))
    assert not _can_offer_probe(dict(payload, work_accounting=dict(work_units=3)))
    assert not _can_offer_probe(dict(payload, plan={"validation_policy": {"visual": {"mode": "required"}}}))
    assert not _can_offer_probe(dict(payload, probe_feedback={"cases": []}))
    assert not _can_offer_probe(dict(payload, native_feedback_v1=False))


@pytest.mark.asyncio
async def test_probe_feedback_is_bound_to_attempt_step_source_checkpoint_and_result(monkeypatch):
    from app.workflows.handlers import native_generation, parameter_probe

    request = SimpleNamespace(tenant_id=uuid4(), workflow_run_id=uuid4(), expected_base_revision_id=uuid4())
    source = ProbeSource(revision_id=request.expected_base_revision_id, checkpoint_id=uuid4(),
                         fcstd_sha256="a" * 64, request=query())
    code = source.model_dump_json()
    digest = hashlib.sha256(code.encode()).hexdigest()
    row = dict(id=uuid4(), generator_kind=PROBE_KIND, candidate_build_id=uuid4(), source_hash=digest, source_code=code)
    monkeypatch.setattr(native_generation, "get_generated_source_for_step", AsyncMock(return_value=row))
    observation = dict(schema_version="freecad-probe-result.v1", source_hash=digest,
                       base_fcstd_sha256=source.fcstd_sha256, cases=[{"status": "observed"}])
    data = dict(status="observed", attempt_id=str(uuid4()), observation=observation)
    record = dict(source_id=row["id"], step_key="trial", attempt_id=data["attempt_id"],
                  result_payload=data, result_payload_hash=canonical_sha256(data))
    conn = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
        mappings=lambda: SimpleNamespace(all=lambda: [record]))))
    receipt = parameter_probe._receipt(data, "trial")["receipt"]
    payload = dict(candidate_build_id=row["candidate_build_id"], checkpoint_manifest_id=source.checkpoint_id,
                   probe_feedback=receipt)

    async def resolve(**changes):
        return await native_generation._resolve_probe_feedback(conn, request, {**payload, **changes})

    assert await resolve() == await resolve(probe_feedback=observation) == observation
    for field in ("step_key", "attempt_id", "observation_sha256", "source_hash"):
        with pytest.raises(ApplicationError, match="Trial result"):
            await resolve(probe_feedback={**receipt, field: "wrong"})
    for key in ("candidate_build_id", "checkpoint_manifest_id"):
        with pytest.raises(ApplicationError, match="Trial"):
            await resolve(**{key: uuid4()})
    with pytest.raises(ApplicationError, match="Trial result"):
        await resolve(probe_feedback={**observation, "cases": []})
    data["observation"]["cases"] = []
    with pytest.raises(ApplicationError, match="Trial result"):
        await resolve(probe_feedback=parameter_probe._receipt(data, "trial")["receipt"])


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["replay", "other_source", "wrong_digest", "stale", "cancel", "timeout"])
async def test_probe_recovery_never_publishes_an_edit(scenario, monkeypatch):
    from app.workflows.handlers import native_generation, parameter_probe as handler
    from app.execution.contracts import ExecutionStatus

    revision = uuid4()
    request = SimpleNamespace(operation="modify", workflow_run_id=uuid4(), tenant_id=uuid4(),
        principal_id=uuid4(), project_id=uuid4(), branch_id=uuid4(), expected_base_revision_id=revision,
        structured_modification=None, revision_restore=None, operation_context=None)
    source = ProbeSource(revision_id=revision, checkpoint_id=None, fcstd_sha256="a" * 64, request=query())
    code = source.model_dump_json()
    digest = hashlib.sha256(code.encode()).hexdigest()
    row = dict(id=uuid4(), generator_kind=PROBE_KIND, candidate_build_id=uuid4(), source_hash=digest, source_code=code)
    payload = dict(native_feedback_v1=True, checkpoint_enabled=True, step={"step_key":"trial"},
        candidate_build_id=row["candidate_build_id"], source_id=row["id"], source_hash=digest)
    cached = {"attempt_id": str(uuid4()), "observation": {"source_hash": digest, "base_fcstd_sha256": source.fcstd_sha256}}
    if scenario == "other_source":
        row["id"] = uuid4()
    if scenario == "wrong_digest":
        cached["observation"]["source_hash"] = "c" * 64

    @asynccontextmanager
    async def transaction(*args, **kwargs):
        yield SimpleNamespace(scalar=AsyncMock(return_value=uuid4() if scenario == "stale" else revision))

    monkeypatch.setattr(handler, "tenant_transaction", transaction)
    monkeypatch.setattr(handler, "agent_v2_request", lambda payload: request)
    monkeypatch.setattr(handler, "execution_identity", lambda: SimpleNamespace(attempt=1))
    monkeypatch.setattr(handler, "maintain_attempt_lease", transaction)
    monkeypatch.setattr(native_generation, "get_generated_source_for_step", AsyncMock(return_value=row))
    saved = scenario in {"replay", "other_source", "wrong_digest"}
    monkeypatch.setattr(handler, "stored_execution_result", AsyncMock(return_value=cached if saved else None))
    prepare = AsyncMock(return_value=(uuid4(), uuid4(), "token", 1))
    monkeypatch.setattr(handler, "prepare_agent_execution_attempt", prepare)
    completed, failed = AsyncMock(), AsyncMock()
    monkeypatch.setattr(handler, "complete_attempt", completed)
    monkeypatch.setattr(handler, "mark_execution_failure", failed)
    directories = []

    async def simulate(*args):
        directories.append(args[-1])
        if scenario == "cancel":
            raise asyncio.CancelledError
        error = SimpleNamespace(code="execution_timeout", retryable=False, message="timeout")
        raise handler._ProbeExecutionFailure(SimpleNamespace(status=ExecutionStatus.TIMED_OUT, error=error))

    monkeypatch.setattr(handler, "_run", simulate)
    if scenario == "replay":
        reply = await handler.agent_probe_freecad(payload, backend=None)
        assert "observation" not in reply and reply["receipt"]["attempt_id"] == cached["attempt_id"]
        assert reply["receipt"]["source_hash"] == digest and reply["receipt"]["step_key"] == "trial"
    else:
        with pytest.raises(asyncio.CancelledError if scenario == "cancel" else ApplicationError):
            await handler.agent_probe_freecad(payload, backend=None)
    if scenario in {"cancel", "timeout"}:
        assert not directories[0].exists()
        assert failed.await_args.kwargs["status"] == (
            ExecutionStatus.CANCELLED if scenario == "cancel" else ExecutionStatus.TIMED_OUT)
    else:
        prepare.assert_not_awaited()
        failed.assert_not_awaited()
    completed.assert_not_awaited()
