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
async def test_batch_description_reuses_only_already_returned_actions(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "freecad_allow_programs", False)
    provider = ProviderTurns(
        [call("freecad_describe_operation", {"actions": ["sketch.create", "sketch.add_profile",
            "feature.pad", "feature.pocket", "document.export"]}, "batch")],
        [call("freecad_describe_operation", {"actions": ["sketch.create", "feature.hole",
            "api.execute"]}, "extra")],
        [call("freecad_execute", _valid_plan(), "build")])
    result = await generate(provider)
    first, second = (row["result"]["operations"] for row in result.provenance["tool_calls"])
    assert len(first) == 5
    assert all(row["parameters"] and row["execution_tool"] == "freecad_execute" for row in first)
    assert second[0] == {"action": "sketch.create", "see_tool_call_id": "batch"}
    assert second[1]["parameters"] and second[2]["restriction"] == "freecad_program_disabled"
    assert all("freecad_execute_api" not in str(row["tools"]) for row in provider.requests)
    assert len(provider.requests) == 3


def test_batch_description_enforces_read_only_scope_and_size():
    from pydantic import ValidationError
    from app.freecad.agent_tools import OperationQuery
    name = "freecad_describe_operation"
    schema = OperationQuery.tool_schema()
    jsonschema.validate({"action": "feature.hole"}, schema)
    jsonschema.validate({"actions": ["feature.hole", "document.export"]}, schema)
    queried = read_tool(name, {"actions": ["feature.pad", "api.execute"]},
                        state=None, patch_tool="freecad_patch_cut")
    assert all(item["execution_tool"] is None for item in queried["operations"])
    for invalid in ({"actions": []}, {"actions": ["feature.pad"] * 9}, {"actions": ["feature.pad"] * 2},
                    {"actions": ["feature.pad"], "action": "sketch.create"}, {}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(invalid, schema)
        with pytest.raises(ValidationError):
            read_tool(name, invalid, state=None)


@pytest.mark.asyncio
async def test_new_sketch_reports_conflicting_coordinates_and_fixed_arc_before_execution(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "freecad_allow_programs", False)
    plan = _valid_plan()
    operations = plan['operations']
    operations[1]['args']['geometry'] = dict(kind='arc', center=dict(x=3, y=0), radius_mm=1,
                                            start_angle_deg=0, end_angle_deg=180)
    operations.insert(2, dict(op_id='line', action='sketch.add_geometry', args=dict(
        sketch='BaseSketch', geometry=dict(kind='line', start=dict(x=2, y=0), end=dict(x=4, y=0)))))
    def constrain(name, kind, index, pos=None, **rest):
        operations.insert(-2, dict(op_id=name, action='sketch.add_constraint', args=dict(
            sketch='BaseSketch', kind=kind, first=dict(geometry_index=index, point_position=pos), **rest)))
    constrain('connect', 'coincident', 1, 1, second=dict(geometry_index=0, point_position=2))
    constrain('left', 'distance_x', 1, 1, value_mm=2)
    constrain('left-y', 'distance_y', 1, 1, value_mm=0)
    constrain('right', 'distance_x', 0, 1, value_mm=4)
    constrain('right-y', 'distance_y', 0, 1, value_mm=0)
    constrain('arc-radius', 'radius', 0, value_mm=1)
    corrected = copy.deepcopy(plan)
    corrected['operations'][-3]['args']['driving'] = False
    constrain('inconsistent', 'distance_x', 0, 2, value_mm=4)
    provider = ProviderTurns([call('freecad_execute', plan)], [call('freecad_execute', corrected)])
    result = await generate(provider)
    rejection = next(m for m in provider.requests[1]['messages'] if m['role'] == 'tool')
    reason = json.loads(rejection['content'])
    assert reason['executed'] is False
    assert 'left and inconsistent' in reason['error'] and 'arc-radius' in reason['error']
    assert result.operation_plan.operations[-3].args['driving'] is False


@pytest.mark.asyncio
async def test_program_policy_survives_discovery_and_a_forged_program_call(monkeypatch):
    from app.config import settings
    from app.freecad.agent_tools import execution_plan

    monkeypatch.setattr(settings, "freecad_allow_programs", False)
    with pytest.raises(ValueError, match="freecad_program_disabled"):
        execution_plan("freecad_execute", {"operations": [{"action": "api.execute"}]})
    provider = ProviderTurns([call("freecad_describe_operation", {"action": "api.execute"})],
        [call("freecad_execute_api", {"source": "pass", "objects": ["Body"], "formats": ["fcstd", "step", "stl"]})],
        [call("freecad_execute", _valid_plan(), "typed")])
    result = await generate(provider)
    assert len(provider.requests) == 3
    for turn in provider.requests:
        tools = {v["function"]["name"]: v["function"] for v in turn["tools"]}
        assert 'freecad_execute_api' not in tools
        assert 'api.execute' not in tools['freecad_describe_operation']['parameters']['properties']['action']['enum']
    assert result.provenance['tool_calls'][0]['result']['execution_tool'] is None
    assert 'freecad_program_disabled' in provider.requests[2]['messages'][-1]['content']
    assert all(op.action != 'api.execute' for op in result.operation_plan.operations)


@pytest.mark.asyncio
async def test_reviewed_construction_discovers_program_submission_only_on_demand():
    provider = ProviderTurns([call("freecad_describe_operation", {"action": "api.execute"})],
        [call("freecad_execute_api", {"source": "obj = document.addObject('Part::Box','PartBox')",
            "objects": ["PartBox"], "formats": ["fcstd", "step"]}, "build")])
    result = await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)._complete(
        user_payload={"task": "generate", "requirements": {"design_state": {"active": [{}]}}},
        generator_kind="freecad_operations", output_formats=("step",), base_state=None)
    menus = [{t['function']['name'] for t in r['tools']} for r in provider.requests]
    assert 'freecad_execute' in menus[0] and 'freecad_execute_api' not in menus[0]
    assert menus[1] - menus[0] == {'freecad_execute_api'}
    assert result.operation_plan.operations[0].action == 'api.execute'


@pytest.mark.asyncio
async def test_reviewed_construction_rejects_undiscovered_program_and_recovers_with_typed_plan():
    provider = ProviderTurns([call("freecad_execute_api", {
        "source": "obj = document.addObject('Part::Box','PartBox')",
        "objects": ["PartBox"], "formats": ["fcstd", "step", "stl"]})],
        [call("freecad_execute", _valid_plan(), "typed")])
    result = await FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)._complete(
        user_payload={"task": "generate", "requirements": {"design_state": {"active": [{}]}}},
        generator_kind="freecad_operations", output_formats=("step", "stl"), base_state=None)
    rejection = next(m for m in provider.requests[1]["messages"] if m["role"] == "tool")
    assert "first describe api.execute" in rejection["content"]
    assert json.loads(rejection["content"])["executed"] is False
    assert all(op.action != "api.execute" for op in result.operation_plan.operations)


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
    path = tmp_path / "api_catalog.json"
    path.write_text(json.dumps(dict(freecad="26.3.0", gui=False, functional_coverage="unverified",
                                    modules=[dict(module="Part", symbols=[])])))
    reads = []
    read = api_catalog.Path.read_text
    def counted(file, *args, **kwargs):
        reads.append(file)
        return read(file, *args, **kwargs)
    monkeypatch.setattr(api_catalog.Path, "read_text", counted)
    page = read_tool("freecad_discover", {}, state=None)
    page["entries"][0]["module"] = "changed in one session"
    assert read_tool("freecad_discover", {"limit": 1}, state=None)["entries"][0]["module"] == "Part"
    assert reads == [path]
    path.write_text(json.dumps({"freecad": "old"}))
    with pytest.raises(ValueError, match="version mismatch"):
        read_tool("freecad_discover", {}, state=None)


@pytest.mark.asyncio
async def test_dynamic_command_must_submit_typed_operations_and_keeps_its_audit_identity(monkeypatch):
    from pydantic import BaseModel
    from app.freecad.agent_tools import AGENT_TOOLS, AgentTool

    class Pad(BaseModel):
        length_mm: float

    def propose(args, *, required_formats, **_):
        proposal = _valid_plan()
        proposal['operations'][2]['args']['length_mm'] = args.length_mm
        proposal['operations'][-1]['args']['formats'] = list(required_formats)
        return proposal

    name = 'audit_extrusion'
    monkeypatch.setitem(AGENT_TOOLS, name, AgentTool(Pad, 'Create extrusion', propose,
                                                    requires_document=False, submits_plan=True))
    with pytest.raises(ValueError, match='unknown FreeCAD read tool'):
        read_tool(name, {'length_mm': 12}, state=None)
    provider = ProviderTurns([call(name, {'length_mm': 12})])
    result = await generate(provider)
    assert result.operation_plan.operations[2].args['length_mm'] == 12
    assert result.provenance['execution_tool_call']['function']['name'] == name
    assert 'tool_result' not in result.provenance

    def invalid_program(*args, **kwargs):
        return {'operations': [{'action': 'api.execute'}]}

    monkeypatch.setitem(AGENT_TOOLS, name, AgentTool(Pad, 'Invalid', invalid_program,
                                                    requires_document=False, submits_plan=True))
    provider = ProviderTurns([call(name, {'length_mm': 12})], [call('freecad_execute', _valid_plan())])
    recovered = await generate(provider)
    rejection = next(m for m in provider.requests[1]['messages'] if m['role'] == 'tool')
    assert 'typed operations only' in rejection['content'] and not json.loads(rejection['content'])['executed']
    assert recovered.provenance['execution_tool_call']['function']['name'] == 'freecad_execute'


@pytest.mark.asyncio
async def test_registered_document_read_binds_its_own_schema_handler_and_receipt(monkeypatch):
    from pydantic import BaseModel
    from app.freecad.agent_tools import AgentTool, AGENT_TOOLS

    class Query(BaseModel):
        target: str

    def bounds(query, *, state, **_):
        obj = next(obj for obj in state['objects'] if obj['name'] == query.target)
        return {'bounds': obj.pop('bounds')}

    name = 'audit_read_bounds_xyz'
    state = {'objects': [{'name': 'Pad', 'bounds': [60, 40, 8], 'properties': {'Length': 60}}]}
    with monkeypatch.context() as scope:
        scope.setitem(AGENT_TOOLS, name, AgentTool(Query, 'Read measured bounds', bounds))
        assert name not in {t['function']['name'] for t in tool_schemas(has_document=False)}
        with pytest.raises(ValueError, match='verified checkpoint'):
            read_tool(name, {'target': 'Pad'}, state=None)
        provider = ProviderTurns([call(name, {'target': 'Pad'})],
            [call('freecad_execute', _valid_plan(), 'build')])
        result = await generate(provider, state)
        spec = next(t['function'] for t in provider.requests[0]['tools'] if t['function']['name'] == name)
        assert spec['parameters']['required'] == ['target']
        assert result.provenance['tool_calls'][0]['result'] == {'bounds': [60, 40, 8]}
        inspection, = result.provenance['inspection_calls']
        assert inspection['tool'] == name and inspection['request'] == {'target': 'Pad'}
        assert inspection['result'] == {'bounds': [60, 40, 8]}
        assert len(provider.requests) == 2
        assert state['objects'][0]['bounds'] == [60, 40, 8]
    with pytest.raises(ValueError, match='unknown'):
        read_tool(name, {'target': 'Pad'}, state=state)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,dimension", [("feature.fillet", "radius_mm"), ("feature.chamfer", "size_mm")])
@pytest.mark.parametrize("invalid_owner", ["Body", "Pad"])
async def test_edge_selector_requires_its_owning_feature_before_dispatch(action, dimension, invalid_owner):
    state = {"objects": [{"name": "Body", "type_id": "PartDesign::Body"},
                         {"name": "Pad", "type_id": "PartDesign::Pad"}]}
    def plan(target, owner):
        selector = dict(schema_version="topology-selector.v2", backend="freecad",
                        revision_id="b3a96c07-196f-4eb8-a212-df420617a9c4", object_name=owner,
                        subelement_kind="edge", reference_id="a" * 64)
        args = {"name": "Finish", "target": target, dimension: 2, "use_all_edges": False, "selector": selector}
        return {"operations": [dict(op_id="finish", action=action, args=args), _valid_plan()["operations"][-1]]}

    provider = ProviderTurns([call("freecad_inspect", {"objects": ["Pad"], "fields": ["properties"]})],
                             [call("freecad_execute", plan("Body", invalid_owner), "invalid")],
                             [call("freecad_execute", plan("Pad", "Pad"), "corrected")])
    result = await generate(provider, state)
    assert result.provenance["execution_tool_call"]["id"] == "corrected"
    error = next(json.loads(m["content"]) for m in provider.requests[-1]["messages"]
                 if m.get("tool_call_id") == "invalid")
    assert error["executed"] is False and "selector.object_name" in error["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [3, 4])
async def test_corrected_read_does_not_consume_plan_correction_or_extend_total_budget(limit):
    from app.freecad.contracts import FreeCADPlanningError
    provider = ProviderTurns(
        [call("freecad_inspect", {"objects": [f"Pad{i}" for i in range(10)], "fields": ["properties"]})],
        [call("freecad_inspect", {"objects": ["Pad0"], "fields": ["properties"]})],
        [call("freecad_execute", {"operations": []}, "invalid")],
        [call("freecad_execute", _valid_plan(), "corrected")],
    )
    turn = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)._complete(
        user_payload={"task": "modify"}, generator_kind="freecad_operations", output_formats=("step", "stl"),
        base_state={"objects": [{"name": "Pad0", "properties": {}}]}, max_tool_calls=limit)
    if limit == 3:
        with pytest.raises(FreeCADPlanningError) as stopped:
            await turn
        assert stopped.value.code == "agent_tool_budget_exhausted"
    else:
        result = await turn
        assert result.provenance["execution_tool_call"]["id"] == "corrected"
    assert len(provider.requests) == limit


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


@pytest.mark.parametrize("action,dimension", [("feature.fillet", "radius_mm"), ("feature.chamfer", "size_mm")])
def test_dressup_discovery_only_offers_executable_edge_selectors(action, dimension):
    schema = read_tool("freecad_describe_operation", {"action": action}, state=None)["parameters"]
    owner = dict(backend="freecad", revision_id="b3a96c07-196f-4eb8-a212-df420617a9c4", object_name="Pad")
    args = {"name": "Finish", "target": "Pad", dimension: 1, "use_all_edges": False}
    for selector in [
        dict(owner, schema_version="topology-selector.v1", subelement_kind="edge",
             geometry="circular", axis="z", extreme="max"),
        dict(owner, schema_version="topology-selector.v2", subelement_kind="edge", reference_id="a" * 64),
    ]:
        jsonschema.validate(dict(args, selector=selector), schema)
        if "geometry" in selector:
            selector["geometry"] = "planar"
        else:
            selector["subelement_kind"] = "face"
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(dict(args, selector=selector), schema)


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


@pytest.mark.asyncio
async def test_place_body_returns_type_to_model_before_execution():
    invalid = _valid_plan()
    invalid['operations'].insert(-1, dict(op_id='move', action='assembly.place',
        args=dict(object='Body', translation_mm=[20,0,0])))
    corrected = _valid_plan()
    corrected['operations'].insert(-1, dict(op_id='insert', action='assembly.instance',
        args=dict(object='Copy', source='Body', translation_mm=[20,0,0])))
    corrected['operations'][-1]['args']['objects'] = ['Copy']
    turns = ProviderTurns([call('freecad_execute', invalid)], [call('freecad_execute', corrected)])
    result = await generate(turns)
    feedback = next(m['content'] for m in turns.requests[1]['messages'] if m['role'] == 'tool')
    assert 'App::Link' in feedback and 'PartDesign::Body' in feedback
    assert result.operation_plan.operations[-2].action == 'assembly.instance'


def test_opt_in_tool_is_discovered_in_independent_workers(tmp_path):
    import os
    import subprocess
    import sys

    package = tmp_path / 'test_adapter-1.0.dist-info'
    package.mkdir()
    (package / 'METADATA').write_text('Name: test_adapter\nVersion: 1.0\n')
    (package / 'entry_points.txt').write_text('[wordswave.freecad_tools]\nmeasure_height = test_adapter:tool\n')
    (tmp_path / 'test_adapter.py').write_text('''
from pydantic import BaseModel
from app.freecad.agent_tools import AgentTool
class Query(BaseModel):
    name: str
def read(args, *, state, **_):
    return {'height': state[args.name]}
tool = AgentTool(Query, 'Read checkpoint height', read)
''')
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(tmp_path), *sys.path]),
           'FREECAD_TOOL_EXTENSIONS': '["measure_height"]'}
    script = '''
from app.freecad.agent_tools import read_tool, tool_schemas, installed_tools
assert not installed_tools(())
def names(available):
    return {spec['function']['name'] for spec in tool_schemas(has_document=available)}
assert "measure_height" in names(True) and "measure_height" not in names(False)
assert read_tool("measure_height", {"name":"Part"}, state={"Part":25}) == {"height":25}
'''
    for _ in range(2):
        subprocess.run([sys.executable, '-c', script], check=True, env=env)
