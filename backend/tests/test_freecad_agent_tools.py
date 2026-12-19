"""Protocol tests use scripted provider turns; these are not model-success evidence."""
import copy
import json
from types import SimpleNamespace

import jsonschema
import pytest
from openai.types.chat import ChatCompletion

from app.freecad.agent_tools import read_tool, tool_schemas
from app.contracts.cad_tools import execution_receipt
from app.freecad.operation_generator import FreeCADOperationGenerator
from tests.test_freecad_operation_generator import _plan, _provenance, _valid_plan


def call(name, arguments, identity="call_1"):
    return {"id": identity, "type": "function", "function": {"name": name,
            "arguments": json.dumps(arguments)}}


class ProviderTurns:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        calls = next(self.turns)
        return ChatCompletion(id=f"response-{len(self.requests)}", model="protocol-fixture", created=1,
            object="chat.completion", choices=[{"index": 0, "finish_reason": "tool_calls",
            "message": {"role": "assistant", "tool_calls": calls,
                        "reasoning_content": "synthetic protocol context"}}])


async def generate(provider, state=None):
    return await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)._complete(
        user_payload={"task": "modify" if state else "generate"}, generator_kind="freecad_operations",
        output_formats=("step", "stl"), base_state=state)


@pytest.mark.asyncio
async def test_discover_describe_and_dispatch_actual_api_operation_contract():
    program = {"op_id": "api", "source": "document.addObject('Part::Box', 'Box')",
               "objects": ["Box"], "formats": ["fcstd", "step", "stl"]}
    provider = ProviderTurns(
        [call("freecad_discover", {"module": "Part", "symbol": "makeHelix"}, "discover")],
        [call("freecad_describe_operation", {"action": "api.execute"}, "describe")],
        [call("freecad_execute_api", program, "build")])
    result = await generate(provider)
    assert result.provenance["execution_tool_call"]["id"] == "build"
    assert result.provenance["execution_tool_call"]["function"]["name"] == "freecad_execute_api"
    assert "tool_result" not in result.provenance  # Dispatch is not execution.
    assert result.operation_plan.operations[0].action == "api.execute"
    messages = provider.requests[-1]["messages"]
    replies = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in replies] == ["discover", "describe"]
    assert "Part.makeHelix" in replies[0]["content"]
    assert json.loads(replies[1]["content"])["parameters"]["properties"]["source"]
    assert provider.requests[0]["tool_choice"] == "auto"
    assert all(m['reasoning_content']=='synthetic protocol context' for m in messages if m['role']=='assistant')
    assert "response_format" not in provider.requests[0]
    assert 'Return exactly one JSON object' not in provider.requests[0]['messages'][0]['content']
    assert 'call freecad_execute' in json.loads(provider.requests[0]['messages'][1]['content'])['next_response']
    assert not any(k.startswith("max_") for k in provider.requests[0])


@pytest.mark.asyncio
async def test_repeated_app_varset_discovery_can_still_dispatch_a_native_program():
    # Both reads occurred before the first CAD attempt in the reported workflow.
    query = {"category": "api", "module": "App", "symbol": "VarSet", "limit": 5}
    program = {
        "source": "drivers = document.addObject('App::VarSet', 'Drivers')\n"
                  "drivers.addProperty('App::PropertyLength', 'SizeZ', 'Variables')\n"
                  "drivers.SizeZ = 10\n"
                  "block = document.addObject('Part::Box', 'Block')\n"
                  "block.setExpression('Height', 'Drivers.SizeZ')",
        "objects": ["Block"], "formats": ["fcstd", "step", "stl"],
    }
    provider = ProviderTurns(
        [call("freecad_discover", query, "first")],
        [call("freecad_discover", query, "second")],
        [call("freecad_execute_api", program, "build")],
    )
    result = await generate(provider)
    messages = provider.requests[-1]["messages"]
    replies = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in replies] == ["first", "second"]
    first, second = [json.loads(m["content"])["capability_result"] for m in replies]
    assert first["category"] == "api" and first["entries"] == []
    assert first["resolved_module"] == "FreeCAD"
    assert first["related_object_types"] == [{"name": "App::VarSet", "status": "registered_unverified"}]
    assert first["functional_coverage"] == "not_certified_by_discovery"
    assert second["repeated"] and second["related_object_types"] == first["related_object_types"]
    assert result.provenance["capability_calls"][0]["request"]["module"] == "App"
    assert result.provenance["execution_tool_call"]["id"] == "build"
    assert result.operation_plan.operations[0].args["source"] == program["source"]


@pytest.mark.asyncio
async def test_absent_modules_are_read_misses_without_spending_plan_rejections():
    provider = ProviderTurns(
        [call("freecad_discover", {"module": "UnknownModule"}, "a")],
        [call("freecad_discover", {"module": "AnotherUnknown"}, "b")],
        [call("freecad_execute", {**_valid_plan(), "confirmed": True}, "invalid")],
        [call("freecad_execute", _valid_plan(), "build")],
    )
    result = await generate(provider)
    replies = [json.loads(m["content"]) for m in provider.requests[-1]["messages"] if m["role"] == "tool"]
    for reply in replies[:2]:
        assert reply["capability_result"]["status"] == "module_not_found"
        assert reply["capability_result"]["entries"] == []
    assert replies[2]["status"] == "rejected" and replies[2]["executed"] is False
    assert result.provenance["execution_tool_call"]["id"] == "build"


@pytest.mark.asyncio
async def test_unknown_module_lookup_still_obeys_the_call_budget():
    from app.freecad.contracts import FreeCADPlanningError

    provider = ProviderTurns(*[
        [call("freecad_discover", {"module": f"Unknown{i}"}, f"lookup-{i}")] for i in range(3)
    ])
    with pytest.raises(FreeCADPlanningError) as stopped:
        await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)._complete(
            user_payload={"task": "generate"}, generator_kind="freecad_operations",
            output_formats=("step",), max_tool_calls=2)
    assert stopped.value.code == "agent_tool_budget_exhausted" and len(provider.requests) == 2


def test_discovery_only_recovers_from_a_missing_module(tmp_path, monkeypatch):
    from app.freecad import api_catalog

    args = {"module": "UnknownModule"}
    assert read_tool("freecad_discover", args, state=None)["status"] == "module_not_found"
    monkeypatch.setattr(api_catalog, "__file__", str(tmp_path / "api_catalog.py"))
    with pytest.raises(ValueError, match="has not been generated"):
        read_tool("freecad_discover", args, state=None)
    (tmp_path / "api_catalog.json").write_text(json.dumps({"freecad": "old"}))
    with pytest.raises(ValueError, match="version mismatch"):
        read_tool("freecad_discover", args, state=None)


@pytest.mark.asyncio
async def test_inspection_can_page_beyond_three_calls_without_losing_measured_values():
    provider = ProviderTurns(*[
        [call("freecad_inspect", {"objects": ["Pad"], "fields": ["properties"], "offset": i, "limit": 1}, f"read_{i}")]
        for i in range(4)], [call("freecad_execute", _valid_plan(), "build")])
    state = {"objects": [{"name": "Pad", "properties": {f"p{i}": i for i in range(4)}}]}
    result = await generate(provider, state)
    assert len(result.provenance["inspection_calls"]) == 4
    assert [x["result"]["objects"][0]["properties"]["items"][0]["value"]
            for x in result.provenance["inspection_calls"]] == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_distinct_valid_inspections_cannot_escape_frozen_call_budget():
    from app.freecad.contracts import FreeCADPlanningError
    provider=ProviderTurns(*[[call('freecad_inspect',{'objects':['Pad'],'fields':['properties'],
        'offset':i,'limit':1},f'page-{i}')] for i in range(4)])
    with pytest.raises(FreeCADPlanningError) as stopped:
        await FreeCADOperationGenerator(client=provider,provenance_reader=_provenance)._complete(
            user_payload={'task':'modify'},generator_kind='freecad_operations',output_formats=('step',),
            base_state={'objects':[{'name':'Pad','properties':{f'p{i}':i for i in range(4)}}]},max_tool_calls=3)
    assert stopped.value.code=='agent_tool_budget_exhausted' and len(provider.requests)==3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    [call("commit_revision", {"confirmed": True})],
    [call("freecad_execute", {**_valid_plan(), "confirmed": True})],
    [call("freecad_execute", _valid_plan(), "a"), call("freecad_execute", _valid_plan(), "b")],
])
async def test_invalid_calls_receive_matched_errors_without_execution(bad):
    provider = ProviderTurns(bad, [call("freecad_execute", _valid_plan(), "corrected")])
    result = await generate(provider)
    replies = [m for m in provider.requests[-1]["messages"] if m["role"] == "tool"]
    assert {m["tool_call_id"] for m in replies} == {c["id"] for c in bad}
    assert all(json.loads(m["content"])["executed"] is False for m in replies)
    assert result.provenance["execution_tool_call"]["id"] == "corrected"


@pytest.mark.asyncio
async def test_sketch_body_collision_is_corrected_through_the_function_tool_protocol():
    invalid = _valid_plan()
    invalid['operations'][0]['args']['name'] = 'Body'
    provider = ProviderTurns([call('freecad_execute', invalid, 'collision')],
                             [call('freecad_execute', _valid_plan(), 'corrected')])
    result = await generate(provider)
    reply = next(m for m in provider.requests[-1]['messages'] if m['role'] == 'tool')
    assert reply['tool_call_id'] == 'collision'
    assert json.loads(reply['content'])['executed'] is False
    assert 'sketch name must differ from its body' in reply['content']
    assert result.provenance['execution_tool_call']['id'] == 'corrected'


@pytest.mark.asyncio
async def test_duplicate_inspection_is_rejected_without_unbounded_paid_loop():
    query = {"objects": ["Pad"], "fields": ["properties"]}
    provider = ProviderTurns(*[[call("freecad_inspect", query, str(i))] for i in range(3)])
    with pytest.raises(ValueError, match="repeated without new information"):
        await generate(provider, {"objects": [{"name": "Pad", "properties": {"Length": 10}}]})
    assert len(provider.requests) == 3


def test_schemas_reuse_runtime_contract_and_do_not_expose_authority_fields():
    for spec in tool_schemas(has_document=True):
        schema = spec["function"]["parameters"]
        jsonschema.Draft202012Validator.check_schema(schema)
        assert not {"confirmed", "tenant_id", "principal_id", "object_key"} & schema["properties"].keys()
    assert "freecad_inspect" not in {t["function"]["name"] for t in tool_schemas(has_document=False)}
    described = read_tool("freecad_describe_operation", {"action": "feature.chamfer"}, state=None)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"name": "C", "target": "Body", "size_mm": 1, "edge_scope": "outer"}, described["parameters"])


def test_receipt_does_not_claim_independent_validation_or_saved_version():
    with pytest.raises(ValueError, match="native artifact"):
        execution_receipt(source_id="s", source_hash="h", attempt_id="a", outputs=[])
    result = execution_receipt(source_id="s", source_hash="h", attempt_id="a", outputs=[{"format": "fcstd"}])
    assert result["status"] == "executed" and result["engineering_validation"] == "pending"
    assert result["saved_revision"] is None


@pytest.mark.asyncio
async def test_constraint_patch_rejection_is_recorded_and_corrected_inside_the_tool_loop():
    from tests.test_constraint_patch import context_and_patch
    before, context, patch = context_and_patch()
    bad = copy.deepcopy(patch); bad['sketch'] = 'UnrelatedSketch'
    provider = ProviderTurns(
        [call('freecad_inspect_failure', {'fields': ['constraints', 'construction', 'planned_constraints', 'solver'], 'limit': 64}, 'diagnose')],
        [call('freecad_patch_constraints', bad, 'bad')],
        [call('freecad_patch_constraints', patch, 'fixed')])
    rejected = []
    async def record(evidence): rejected.append(evidence)
    failure = {'operation_id': context['snapshot']['failed_operation_id'],
        'error_code': 'sketch_redundant_constraints', 'details': {'object': context['sketch']},
        'engineering_acceptance': context['acceptance']}
    result = await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance).repair(
        source_code=before.model_dump_json(), failure=failure, base_state=None,
        output_formats=('step','stl'), diagnostic=context['snapshot'], rejection_sink=record)
    assert len(rejected) == 1
    assert rejected[0]['differences'][0]['field'] == 'sketch'
    assert rejected[0]['differences'][0]['after'] == 'UnrelatedSketch'
    assert 'UnrelatedSketch' in rejected[0]['response']
    assert result.provenance['constraint_repair']['acceptance_hash'] == context['acceptance_hash']
    assert all(op in result.operation_plan.operations for op in before.operations
               if op.action != 'sketch.add_constraint' or op.args['sketch'] != context['sketch'])
    replies=[m for m in provider.requests[-1]['messages'] if m['role']=='tool']
    feedback=json.loads(next(m['content'] for m in replies if m['tool_call_id']=='bad'))
    assert feedback['executed'] is False and feedback['differences'][0]['before'] == context['sketch']
    assert all('max_tokens' not in request and 'timeout' not in request for request in provider.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize('budget', ['tool_calls', 'rejections'])
async def test_constraint_feedback_terminates_on_resources_without_time_or_token_limits(monkeypatch, budget):
    from app.config import settings
    from app.freecad.contracts import FreeCADPlanningError
    from tests.test_constraint_patch import context_and_patch
    before, context, patch = context_and_patch()
    bad = copy.deepcopy(patch); bad['sketch'] = 'UnrelatedSketch'
    turns = [[call('freecad_inspect_failure', {'fields': ['solver']}, 'read')]]
    if budget == 'tool_calls':
        monkeypatch.setattr(settings, 'constraint_repair_max_tool_calls', 1)
        code, expected_calls = 'constraint_repair_budget_exhausted', 1
    else:
        monkeypatch.setattr(settings, 'constraint_repair_max_rejections', 2)
        turns += [[call('freecad_patch_constraints', bad, f'bad-{i}')] for i in range(2)]
        code, expected_calls = 'constraint_patch_rejected', 3
    provider = ProviderTurns(*turns)
    rejected = []
    async def record(evidence): rejected.append(evidence)
    failure = {'operation_id': context['snapshot']['failed_operation_id'],
        'error_code': 'sketch_redundant_constraints', 'details': {'object': context['sketch']},
        'engineering_acceptance': context['acceptance']}
    with pytest.raises(FreeCADPlanningError) as error:
        await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance).repair(
            source_code=before.model_dump_json(), failure=failure, base_state=None,
            output_formats=('step','stl'), diagnostic=context['snapshot'], rejection_sink=record)
    assert error.value.code == code
    assert len(provider.requests) == expected_calls
    assert len(rejected) == (0 if budget == 'tool_calls' else 2)
    assert all('max_tokens' not in request and 'timeout' not in request for request in provider.requests)


@pytest.mark.asyncio
async def test_constraint_patch_requires_all_observed_and_pending_constraint_pages():
    from tests.test_constraint_patch import context_and_patch
    before, context, patch = context_and_patch()
    fields = ['constraints', 'construction', 'planned_constraints', 'solver']
    provider = ProviderTurns(
        [call('freecad_inspect_failure', {'fields': fields, 'limit': 1}, 'partial')],
        [call('freecad_patch_constraints', patch, 'premature')],
        [call('freecad_inspect_failure', {'fields': fields, 'offset': 1, 'limit': 64}, 'remaining')],
        [call('freecad_patch_constraints', patch, 'complete')])
    rejected = []
    async def record(evidence): rejected.append(evidence)
    failure = {'operation_id': context['snapshot']['failed_operation_id'],
        'error_code': 'sketch_redundant_constraints', 'details': {'object': context['sketch']},
        'engineering_acceptance': context['acceptance']}
    result = await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance).repair(
        source_code=before.model_dump_json(), failure=failure, base_state=None,
        output_formats=('step','stl'), diagnostic=context['snapshot'], rejection_sink=record)
    assert result.generator_kind == 'freecad_constraint_patch'
    assert len(rejected) == 1 and rejected[0]['differences'][0]['field'] == 'inspection'
    assert rejected[0]['inspection_calls'][0]['result']['planned_constraints']['next_offset'] == 1


@pytest.mark.asyncio
async def test_distinct_empty_catalog_queries_preserve_execution_budget_and_pagination():
    queries = [
        {"category":"command", "symbol":"TechDraw"}, {"category":"workbench"},
        {"category":"command", "symbol":"Page"}, {"category":"workbench", "offset":16},
    ]
    provider = ProviderTurns(*[[call("freecad_discover", {"limit":16, **q}, f"query-{i}")]
                               for i,q in enumerate(queries)], [call("freecad_execute", _valid_plan(), "execute")])
    result = await generate(provider)
    assert result.provenance["execution_tool_call"]["id"] == "execute"
    replies = [json.loads(item["content"])["capability_result"] for item in provider.requests[-1]["messages"] if item["role"]=="tool"]
    assert replies[0]["entries"] == replies[2]["entries"] == []
    assert replies[1]["next_offset"] == replies[3]["offset"] == 16
    assert replies[1]["total"] == 20
    assert "TechDrawWorkbench" in {entry["name"] for entry in replies[3]["entries"]}


@pytest.mark.asyncio
async def test_catalog_repeated_page_stops_with_specific_reason():
    from app.freecad.contracts import FreeCADPlanningError

    provider = ProviderTurns(*[[call("freecad_discover", {"category":"command", "symbol":"Page"}, str(i))]
                               for i in range(3)])
    with pytest.raises(FreeCADPlanningError) as caught:
        await generate(provider)
    assert caught.value.code == "capability_lookup_stalled"
    assert len(provider.requests) == 3
    assert json.loads(provider.requests[-1]["messages"][-1]["content"])["capability_result"]["repeated"]
