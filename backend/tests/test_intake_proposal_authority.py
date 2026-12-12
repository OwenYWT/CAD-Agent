"""Replay saved real planning replies at the unfrozen proposal boundary."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.planner import _planning_format, _v2_requirements_prompt, _validate_v2
from app.contracts.acceptance_v2 import AcceptanceContractV2, RequirementBindingError
from app.domain.requirement_basis import RequirementBasisV1
from app.models.schemas import CADPlan, ModificationPlan
from app.validation import requirement_binding as binding
from app.workflows.handlers.planning import requirements_objective, requirements_sources


RECEIPTS = json.loads((Path(__file__).parent / 'fixtures/intake_1030_receipts.json').read_text())['tasks']


def test_source_parser_gaps_are_not_presented_as_measurement_capability_limits():
    objective = 'Create three coaxial cylindrical segments and a centered axial through bore of diameter 8 mm.'
    sources = [{'source_input_id': 'objective', 'source_kind': 'user', 'text': objective},
               {'source_input_id': 'dimensions', 'source_kind': 'confirmed', 'text': 'Segment heights: 10, 20, 30 mm.'}]
    objective += '\n' + sources[1]['text']
    parsed = binding.extract_source_requirements(objective, requirement_sources=sources)
    assert parsed['unsupported']  # A parser gap exists; the model still receives the full request.
    prompt = _v2_requirements_prompt(objective, 'submit_cad_plan', requirement_sources=sources)
    context = json.loads(prompt.split('Saved requirement sources and quotation references:\n', 1)[1])
    assert context['sources'] == sources
    assert 'unsupported' not in context and 'obligations' not in context
    assert all(set(r) == {'binding_ref', 'source_input_id', 'source_kind', 'source_quote'}
               for r in context['references'])
    assert {r['binding_ref'] for r in context['references']} == {
        r.get('requirement_id') or r['obligation_id']
        for r in [*parsed['requirements'], *parsed['obligations']]}
    assert all(r['source_kind'] == next(s['source_kind'] for s in sources
        if s['source_input_id'] == r['source_input_id']) for r in context['references'])
    assert 'hole_through' in prompt


def replay_inputs(task):
    request = SimpleNamespace(objective=task['objective'], output_formats=task['output_formats'],
        operation_context=SimpleNamespace(requirement_basis=RequirementBasisV1.model_validate(task['requirement_basis'])))
    return requirements_objective(request), requirements_sources(request)


@pytest.mark.parametrize('task', RECEIPTS, ids=lambda t: t['task_id'][:8])
def test_saved_provider_context_cannot_create_or_change_server_authority(task):
    objective, sources = replay_inputs(task)
    for call in task['calls']:
        proposal = deepcopy(call['acceptance'])
        proposal['objective'] = objective
        binding.bind_acceptance_proposal(objective, proposal, requirement_sources=sources)
        contract = AcceptanceContractV2.model_validate(proposal)
        assert contract.source_context is None
        assert binding.validate_requirement_bindings(objective, contract, requirement_sources=sources)['status'] == 'bound'
        assert not proposal['verification_limits']
        # Original checks survive admission; only source-owned metadata changes.
        assert [c['comparison'] for c in proposal['checks']] == [c['comparison'] for c in call['acceptance']['checks']]


@pytest.mark.parametrize('field', ['quantity', 'scope', 'source_kind', 'missing_check'])
def test_server_metadata_binding_never_repairs_or_waives_measurement_requirements(field):
    task = RECEIPTS[-1]
    objective, sources = replay_inputs(task)
    proposal = deepcopy(task['calls'][-1]['acceptance'])
    proposal['objective'] = objective
    if field == 'quantity':
        proposal['checks'][0]['comparison']['value'] = 9
    elif field == 'scope':
        proposal['checks'][0]['scope']['axis'] = [0, 0, 1]
    elif field == 'source_kind':
        proposal['checks'][0]['source_kind'] = 'assumption'
        proposal['checks'][0]['required'] = False
    else:
        proposal['checks'].pop()
    records = binding.bind_acceptance_proposal(objective, proposal, requirement_sources=sources)
    contract = AcceptanceContractV2.model_validate(proposal)
    with pytest.raises(RequirementBindingError):
        _validate_v2(contract, records)
    with pytest.raises(RequirementBindingError):
        binding.validate_requirement_bindings(objective, contract, requirement_sources=sources)


@pytest.mark.parametrize('model,name', [(CADPlan, 'submit_cad_plan'), (ModificationPlan, 'submit_modification_plan')])
def test_new_tool_proposals_do_not_request_server_owned_context(model, name):
    schema = _planning_format(model, name, True, 'engineering-acceptance.v2')['tools'][0]['function']['parameters']
    contract = schema['$defs']['AcceptanceContractV2']
    assert 'source_context' not in contract['properties']
    assert contract['additionalProperties'] is False
    scope = schema['$defs']['MeasurementScopeV2']['properties']
    assert 'matched one-to-one' in scope['centers_mm']['description']
    assert 'document axes' in scope['axis']['description']


def test_frozen_context_still_rejects_a_different_source_even_if_proposal_admission_exists():
    task = RECEIPTS[-1]
    objective, sources = replay_inputs(task)
    frozen = deepcopy(task['calls'][-1]['acceptance'])
    frozen['objective'] = objective
    with pytest.raises(RequirementBindingError, match='source context'):
        binding.validate_requirement_bindings(objective, AcceptanceContractV2.model_validate(frozen), requirement_sources=sources)


def test_only_new_proposals_derive_requiredness_from_the_saved_source():
    task = RECEIPTS[-1]
    objective, sources = replay_inputs(task)
    proposal = deepcopy(task['calls'][-1]['acceptance'])
    proposal['objective'] = objective
    proposal['checks'][0]['required'] = False
    assumption = dict(proposal['checks'][0], check_id='suggested', binding_ref='assumption',
                      source_kind='assumption', source_quote='暂定设计尺寸', required=True)
    proposal['checks'].append(assumption)
    with pytest.raises(ValueError, match='requiredness'):
        AcceptanceContractV2.model_validate(proposal)
    binding.bind_acceptance_proposal(objective, proposal, requirement_sources=sources)
    contract = AcceptanceContractV2.model_validate(proposal)
    assert contract.checks[0].required and not contract.checks[-1].required
    assert binding.validate_requirement_bindings(objective, contract, requirement_sources=sources)['status'] == 'bound'
    schema = _planning_format(CADPlan, 'submit_cad_plan', True, 'engineering-acceptance.v2')
    assert 'required' not in schema['tools'][0]['function']['parameters']['$defs']['AcceptanceCheckV2']['properties']


def test_a_question_is_a_planner_result_without_geometry_or_confirmation_of_a_guess():
    from app.agent.planner import _planning_content
    question = '你想研究内部装配，还是先设计展示用的外形？'
    call = SimpleNamespace(function=SimpleNamespace(name='ask_design_question', arguments=json.dumps({'question':question})))
    reply = _planning_content(SimpleNamespace(tool_calls=[call]), 'submit_cad_plan', True, 'engineering-acceptance.v2')
    assert reply.question == question
    assert not hasattr(reply, 'checks')


def test_a_question_cannot_be_used_as_the_source_of_a_confirmed_dimension():
    request = SimpleNamespace(objective='设计支架', operation_context=None, output_formats=['step'])
    turns = [{'question':'安装孔距是否为 45 mm？', 'answer':'实际孔距为 31 mm'}]
    objective = requirements_objective(request, turns)
    sources = requirements_sources(request, turns)
    check = dict(check_id='pitch', kind='overall_dimension', binding_ref='answer-1', source_kind='confirmed',
                 source_quote='45 mm', required=False, description='安装孔距', comparison={'op':'eq','value':45,'unit':'mm'})
    with pytest.raises(RequirementBindingError, match='saved user input'):
        binding.bind_acceptance_proposal(objective, {'checks':[check]}, requirement_sources=sources)
    check.update(source_quote='31 mm', comparison={'op':'eq','value':31,'unit':'mm'})
    binding.bind_acceptance_proposal(objective, {'checks':[check]}, requirement_sources=sources)
    assert check['required'] and check['comparison']['value'] == 31


@pytest.mark.asyncio
async def test_a_catalog_lookup_returns_only_known_parts_and_preserves_the_actual_tool_exchange():
    from app.agent.planner import Planner
    from tests.test_freecad_agent_tools import ProviderTurns, call
    planner = Planner()
    planner._client = ProviderTurns(
        [call('lookup_standard_part', {'designation':'unknown-part'}, 'missing')],
        [call('lookup_standard_part', {'designation':'NEMA 17'}, 'motor')],
        [call('ask_design_question', {'question':'请确认实际电机型号与底座孔距。'}, 'question')])
    result = await planner.plan_new([{'role':'user', 'content':'设计一个电机支架'}], require_acceptance=True,
                                    acceptance_version='engineering-acceptance.v2')
    history = planner._client.requests[-1]['messages']
    records = json.loads(history[-1]['content'])
    assert records == result.part_references and records[0]['mount_threads'] == '4 × M3'
    assert history[-1]['tool_call_id'] == 'motor' and history[-2]['reasoning_content']
    assert json.loads(history[-3]['content']) == []
