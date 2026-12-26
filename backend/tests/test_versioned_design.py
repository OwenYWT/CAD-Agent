"""Exercise actual planning tools. Only the external provider and persistence are replaced."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.code_gen import CodeGenerator
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.planner import Planner
from app.agent.requirements import Measurement, Obligation, plan_requirements
from app.contracts.acceptance_v2 import AcceptanceCheckV2, AcceptanceContractV2, RequirementBindingError
from app.contracts.feature_patterns import select_bores
from app.contracts.geometry_request import CUT_PROFILE_VERSION
from app.models.workflow_requests import McadAgentWorkflowV2Request
from app.validation.durable_visual import verify_visual_coverage
from app.workflows.handlers import planning
from tests.test_freecad_agent_tools import ProviderTurns, call


def request(text='板宽50mm', **options):
    args = dict(operation='generate', modeling_backend='auto', objective=text)
    args.update(options)
    return McadAgentWorkflowV2Request(**{key: uuid4() for key in (
        'workflow_run_id', 'tenant_id', 'project_id', 'principal_id', 'branch_id', 'expected_base_revision_id'
    )}, **args)


def provider(*steps):
    planner = Planner()
    planner._client = ProviderTurns(*([call(name, data)] for name, data in steps))
    return planner


def proposals(width=50, *, text='板宽50mm', source='t1'):
    ref = dict(source_id=source, quote=text, condition=f'板宽 {width} mm')
    measurement = dict(kind='overall_dimension', scope=dict(axis=[0, 1, 0]),
                       comparison=dict(op='eq', value=width, unit='mm'))
    inspection = dict(obligations=[dict(id='measure', evidence='geometry', measurements=[measurement], **ref)])
    design = dict(description='设计图', part_type='plate', dimensions=dict(width=width),
                  active=[dict(id='width', part_id='plate', feature_id='outline', values_mm=dict(width=width), **ref)])
    review = dict(decision='agree', coverage={'width': ['measure']}, explanation='核对原话和最新方案后同意')
    return [('submit_inspection', inspection), ('submit_design', design), ('review_design', review)]


@pytest.mark.asyncio
async def test_review_reuses_catalog_but_inspection_and_design_stay_independent():
    inspect, design, agree = proposals()
    planner = provider(('lookup_standard_part', {'designation': 'M6'}), inspect,
                       ('lookup_standard_part', {'designation': '608'}), design, agree)
    plan, _ = await plan_requirements(planner, request(), [])
    payloads = [json.loads(planner._client.requests[i]['messages'][1]['content']) for i in (0, 2, 4)]
    assert [[part['designation'] for part in row['catalog']] for row in payloads] == [[], ['M6'], ['M6', '608']]
    assert 'design' not in payloads[0] and 'inspection' not in payloads[1]
    assert payloads[2]['design'] and payloads[2]['inspection']
    assert list(plan.design_brief.design_state.coverage) == ['width']


@pytest.mark.asyncio
async def test_native_planning_hashes_the_structured_document_passed_to_inspection(monkeypatch):
    import hashlib
    from unittest.mock import AsyncMock
    from tests.test_native_selection import example, freeze_selection

    @asynccontextmanager
    async def transaction(*args, **kwargs):
        yield None

    async def store(*args, **kwargs):
        return kwargs.get('result')

    state, projection, selection = example()
    base = selection.revision_id
    objective = '板宽50mm'
    state.update(revision_id=str(base), engineering_evidence=[{'source':'reference'}],
                 selection_context=freeze_selection(projection, selection, revision_id=base,
                                                    state_version=2, objective=objective))
    context = dict(rule='explicit_rest_operation', source_channel='rest', requested_operation='modify',
                   resolved_operation='modify', requested_modeling_backend='auto', submission_modeling_backend='freecad',
                   base_revision_id=base, base_source_kind='fcstd_artifact', base_source_id=uuid4(),
                   base_source_sha256='a'*64, selection_context=selection)
    task = request(objective, operation='modify', modeling_backend='freecad', operation_context=context)
    task = task.model_copy(update={'expected_base_revision_id':base, 'document_queue':True})
    monkeypatch.setattr(planning, 'tenant_transaction', transaction)
    monkeypatch.setattr(planning, '_freecad_revision_state', AsyncMock(return_value=state))
    monkeypatch.setattr(planning, '_start_agent_logical_step', AsyncMock(return_value=uuid4()))
    saved = AsyncMock()
    monkeypatch.setattr(planning, '_save_review_draft', saved)
    monkeypatch.setattr(planning, 'frozen_operation_version', AsyncMock(return_value=2))
    for name in ('_stored_agent_step_result', '_complete_agent_logical_step', '_fail_agent_logical_step'):
        monkeypatch.setattr(planning, name, store)
    monkeypatch.setattr('app.services.revision_validation.revision_design_history', AsyncMock(return_value=(None, (), ())))
    monkeypatch.setattr('app.services.revision_validation.revision_geometry_baseline', AsyncMock(return_value={}))
    monkeypatch.setattr('app.llm.get_last_chat_completion_provenance', lambda: {'provider':'fixture'})
    planner = provider(*proposals())
    result = await planning.agent_requirements(dict(**task.temporal_payload(), review_workspace_v1=True,
        design_state_v1=True, engineering_acceptance_v1=True, acceptance_bindings_v2=True),
        durable_planner=DurableAgentPlanner(planner=planner))
    doc = json.loads(planner._client.requests[0]['messages'][1]['content'])['document']
    assert doc['selection_context'] == state['selection_context']
    encoded = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    assert result['engineering_context']['references'] == ['reference']
    assert result['native_context']['context_sha256'] == result['engineering_context']['context_sha256'] == hashlib.sha256(encoded).hexdigest()
    # A caller may omit the version on initial submission. Retry always has
    # the queued operation's original version, never a fresh read of Head.
    saved_request, draft = saved.await_args.args
    assert saved_request.expected_state_version == 2
    monkeypatch.setattr(planning, '_read_review_draft', AsyncMock(return_value=draft.model_dump(mode='json')))
    retry = task.model_copy(update={'workflow_run_id':uuid4(), 'expected_state_version':2,
                                    'review_draft_event_id':uuid4()})
    p = provider(proposals()[-1])
    await planning.agent_requirements(dict(**retry.temporal_payload(), review_workspace_v1=True,
        design_state_v1=True, engineering_acceptance_v1=True, acceptance_bindings_v2=True),
        durable_planner=DurableAgentPlanner(planner=p))
    assert len(p._client.requests) == 1


@pytest.mark.asyncio
async def test_durable_intake_preserves_context_without_legacy_reinterpretation(monkeypatch):
    @asynccontextmanager
    async def tx(*args, **kwargs):
        yield None

    async def store(*args, **kwargs):
        return kwargs.get('result')

    async def start(*args, **kwargs):
        return uuid4()

    monkeypatch.setattr(planning, 'tenant_transaction', tx)
    monkeypatch.setattr(planning, '_start_agent_logical_step', start)
    for name in ('_stored_agent_step_result', '_complete_agent_logical_step', '_fail_agent_logical_step'):
        monkeypatch.setattr(planning, name, store)
    inspection = Measurement.model_json_schema()
    contract = AcceptanceCheckV2.model_json_schema()
    assert inspection['properties']['kind']['description'] == contract['properties']['kind']['description']
    assert inspection['allOf'] == contract['allOf']
    p = provider(*proposals())
    service = DurableAgentPlanner(planner=p)
    answers = [dict(question='改哪里？', answer=s) for s in ('宽度改为60mm', '撤回这次加宽，其他不变')]
    payload = dict(**request().temporal_payload(), design_state_v1=True, engineering_acceptance_v1=True,
                   acceptance_bindings_v2=True, backend_policy_v1=True, validation_repair_v2=True, clarifications=answers)
    result = await planning.agent_requirements(payload, durable_planner=service)
    plan = (await planning.agent_plan(dict(payload, requirements=result['requirements']), durable_planner=service))['plan']
    state = plan['design_brief']['design_state']
    assert [i['text'] for i in state['inputs']] == ['板宽50mm', '宽度改为60mm', '撤回这次加宽，其他不变']
    assert state['active'][0]['values_mm'] == {'width': 50}
    assert plan['design_brief']['acceptance']['checks'][0]['comparison']['value'] == 50
    assert plan['validation_policy']['visual']['mode'] == 'required'
    messages = [json.loads(item['messages'][-1]['content']) for item in p._client.requests]
    assert len(messages) == 3
    assert 'design' not in messages[0] and 'inspection' not in messages[1]
    assert messages[2]['inspection'] and messages[2]['design']


@pytest.mark.asyncio
async def test_protected_region_touching_only_the_boundary_is_corrected_before_freeze():
    text = '保留底部的材料'
    def inspection(top):
        name, data = proposals(text=text)[0]
        data['obligations'][0]['measurements'] = [dict(
            kind='unchanged_material',
            scope=dict(region_min_mm=[-5, -5, -2], region_max_mm=[5, 5, top]),
            comparison=dict(op='eq', value=0, unit='mm3'))]
        return name, data

    bounds = dict(x_min=-10, y_min=-10, z_min=0, x_max=10, y_max=10, z_max=8)
    p = provider(inspection(0), inspection(2), *proposals(text=text)[1:])
    plan, _ = await plan_requirements(p, request(text, operation='modify'), [],
                                     base_state={'verified_acceptance': {'bounds_mm': bounds}})
    assert len(p._client.requests) == 4
    assert 'positive volume' in p._client.requests[1]['messages'][-1]['content']
    assert plan.acceptance.checks[0].scope.region_max_mm[2] == 2


def test_fit_obligation_cannot_freeze_a_local_sample_or_an_unrelated_empty_box():
    gap = dict(kind='planar_gap', scope=dict(axis=[0,0,1], gap_datum_mm=[0,0,1]),
               comparison=dict(op='eq', value=32, unit='mm'))
    item = dict(id='fit', source_id='t1', quote='安装适配', condition='净空', evidence='geometry')
    with pytest.raises(ValueError, match='gap_purpose'):
        Obligation(**item, measurements=[gap])
    Obligation(**item, gap_purpose='local_distance', measurements=[gap])
    def envelope(z):
        return dict(kind='interference_volume', scope=dict(region_min_mm=[-5,-5,z], region_max_mm=[5,5,32]),
                    comparison=dict(op='eq', value=0, unit='mm3'))
    for measures in ([gap], [gap, envelope(2)], [gap, envelope(1)]):
        with pytest.raises(ValueError, match='interference_volume'):
            Obligation(**item, gap_purpose='mating_fit', measurements=measures)
    Obligation(**item, gap_purpose='mating_fit', measurements=[gap, envelope(0)])


@pytest.mark.asyncio
async def test_material_inverse_requires_verified_direct_parent_and_no_partial_mask():
    parent, unrelated = str(uuid4()), str(uuid4())
    text = '撤销上次更改'
    inspect, design, review = proposals(text=text)
    def restore(target):
        item = inspect[1]['obligations'][0]
        return 'submit_inspection', dict(obligations=[dict(item, measurements=[dict(
            kind='unchanged_material', scope=dict(restore_revision_id=target),
            comparison=dict(op='eq', value=0, unit='mm3'))])])
    planner = provider(restore(unrelated), restore(parent), design, review)
    plan, _ = await plan_requirements(planner, request(text, operation='modify', modeling_backend='freecad'),
        [], base_state={'material_parent_revision_id': parent, 'objects': []})
    assert 'direct parent' in planner._client.requests[1]['messages'][-1]['content']
    contract = plan.acceptance
    assert str(contract.checks[0].scope.restore_revision_id) == parent
    raw = contract.model_dump(mode='json')
    check = raw['checks'][0]
    with pytest.raises(ValueError, match='entire direct parent'):
        AcceptanceContractV2.model_validate({**raw, 'checks': [{**check, 'scope': {
            'restore_revision_id': parent, 'region_min_mm': [0,0,0], 'region_max_mm': [1,1,1]}}]})
    with pytest.raises(ValueError, match='single baseline'):
        AcceptanceContractV2.model_validate({**raw, 'checks': [check, {**check, 'check_id': 'current',
            'scope': {'region_min_mm': [0,0,0], 'region_max_mm': [1,1,1]}}]})


@pytest.mark.asyncio
async def test_review_independently_checks_gap_purpose_before_coverage_agreement():
    text = '留出32毫米供配件装入'
    inspection, design, review = proposals(32, text=text)
    design[1]['dimensions']['contact_edge_y'] = 5
    gap = dict(kind='planar_gap', scope=dict(axis=[0,0,1], gap_datum_mm=[0,0,1]),
               comparison=dict(op='eq', value=32, unit='mm'))
    volume = dict(kind='interference_volume', scope=dict(region_min_mm=[-5,-5,0], region_max_mm=[5,5,32]),
                  comparison=dict(op='eq', value=0, unit='mm3'))
    item = inspection[1]['obligations'][0]
    item.update(gap_purpose='local_distance', measurements=[gap])
    review[1]['gap_purposes'] = {'measure': 'mating_fit'}
    corrected = ('submit_inspection', {'obligations': [dict(item, gap_purpose='mating_fit',
                                                            measurements=[gap, volume])]})
    p = provider(inspection, design, review, ('review_design', dict(decision='reconsider_inspection',
                 explanation='需验证整个配合体积')), corrected, review)
    plan, _ = await plan_requirements(p, request(text), [])
    first = json.loads(p._client.requests[2]['messages'][1]['content'])
    assert 'gap_purpose' not in first['inspection']['obligations'][0]
    assert 'gap_purposes' in p._client.requests[3]['messages'][-1]['content']
    initial = json.loads(p._client.requests[0]['messages'][1]['content'])
    revision = json.loads(p._client.requests[4]['messages'][1]['content'])
    assert 'proposed_dimensions_for_location' not in initial and 'previous_inspection' not in initial
    assert 'design' not in revision
    assert revision['proposed_construction']['dimensions']['contact_edge_y'] == 5
    assert revision['previous_inspection']['obligations'][0]['gap_purpose'] == 'local_distance'
    assert [c.kind for c in plan.design_brief.acceptance.checks] == ['planar_gap', 'interference_volume']


@pytest.mark.asyncio
async def test_independent_review_receives_executable_scope_semantics_for_active_checks_only():
    text = '外侧所有边倒角1mm，保留孔口'
    inspect, design, review = proposals(text=text)
    inspect[1]['obligations'][0]['measurements'] = [dict(
        kind='unchanged_material', scope=dict(outer_chamfer_mm=1),
        comparison=dict(op='eq', value=0, unit='mm3'))]
    p = provider(inspect, design, review)
    await plan_requirements(p, request(text, operation='modify', modeling_backend='freecad'), [],
                            base_state={'objects': [], 'revision_id':str(uuid4())})
    message = json.loads(p._client.requests[-1]['messages'][-1]['content'])
    assert set(message['measurement_scope_definitions']) == {'outer_chamfer_mm'}
    assert 'symmetric difference' in message['measurement_scope_definitions']['outer_chamfer_mm']
    assert message['kernel_checks'][0]['scope'] == {'outer_chamfer_mm': 1}


@pytest.mark.asyncio
async def test_reconsidering_wrong_inspection_cannot_overwrite_correct_design():
    inspect, design, agree = proposals()
    wrong = proposals(60)[0]
    p = provider(wrong, design, ('review_design', dict(decision='reconsider_inspection',
                  explanation='测量目标应为50')), inspect, agree)
    plan, _ = await plan_requirements(p, request(), [])
    assert plan.dimensions == {'width': 50}
    assert len(p._client.requests) == 5
    assert plan.design_brief.acceptance.checks[0].comparison.value == 50
    assert 'design' not in json.loads(p._client.requests[3]['messages'][-1]['content'])


@pytest.mark.parametrize('text', ['设计一个可夹在 25 mm 桌板上的耳机挂钩', '帮我做个耳机挂架，能夹住厚 2.5 厘米的桌面'],
                         ids=['original', 'paraphrase'])
@pytest.mark.asyncio
async def test_correct_attribution_after_geometry_revision_preserves_design_and_limits(text):
    ref = dict(source_id='t1', quote=text)
    fit = dict(id='fit', part_id='body', feature_id='jaw', condition='适配厚 25 mm 的桌板',
               values_mm={'desk_thickness': 25}, **ref)
    hook = dict(id='hang', part_id='body', feature_id='arm', condition='可挂耳机', **ref)
    inspection = ('submit_inspection', dict(obligations=[
        dict(id='clearance', condition=fit['condition'], evidence='unverified', **ref),
        dict(id='form', condition=hook['condition'], evidence='visible', **ref)]))
    first = dict(description='带止挡唇的夹体', part_type='clip', active=[fit, hook], dimensions={'gap': 24.6})
    revised = dict(description='带螺钉的夹体', part_type='assembly', strategy='螺钉顶紧',
                   dimensions={'gap': 25.6, 'depth': 32}, assumptions=['选用 M6 螺钉'], features=['压垫'],
                   active=[{**fit, 'condition': '夹口净高 25.6 mm，深 32 mm，入口倒角 1 mm',
                            'values_mm': {'desk_thickness': 25, 'gap': 25.6, 'depth': 32, 'chamfer': 1}}, hook])
    p = provider(inspection, ('submit_design', first),
                 ('review_design', dict(decision='reconsider_design', explanation='止挡唇侵占夹口')),
                 ('submit_design', revised),
                 ('review_design', dict(decision='reconsider_attribution', explanation='自选构造尺寸被列为要求')),
                 ('correct_attribution', dict(active=[fit, hook], moved_assumptions=['入口倒角 1 mm'])),
                 ('review_design', dict(decision='agree', explanation='来源与方案均已核对',
                                        coverage={'fit': ['clearance'], 'hang': ['form']})))
    plan, _ = await plan_requirements(p, request(text), [])
    brief = plan.design_brief
    assert plan.dimensions == revised['dimensions'] and plan.modeling_hint == revised['strategy']
    assert plan.features == ['压垫'] and brief.assumptions == ['选用 M6 螺钉', '入口倒角 1 mm']
    assert brief.functional_requirements == [fit['condition'], hook['condition']]
    assert brief.design_state.active[0].values_mm == {'desk_thickness': 25}
    assert not brief.design_state.retired and len(brief.design_state.inputs) == 1
    assert brief.acceptance.manual_review_only and brief.acceptance.verification_limits == (text,)
    assert [c.kind for c in brief.acceptance.checks] == ['solid_count']
    dialogs = [json.loads(r['messages'][-1]['content']) for r in p._client.requests]
    assert len(dialogs) == 7
    assert [t['function']['name'] for t in p._client.requests[5]['tools']] == ['correct_attribution']
    assert dialogs[5]['design'] == dialogs[4]['design'] and 'inspection' not in dialogs[5]
    assert dialogs[6]['inspection'] == dialogs[4]['inspection'] == dialogs[2]['inspection']
    assert dialogs[6]['design']['active'][0] == fit
    assert dialogs[6]['design']['dimensions'] == revised['dimensions']


@pytest.mark.asyncio
async def test_correction_discards_only_known_draft_ids_without_creating_history():
    inspect, design, agree = proposals()
    width = design[1]['active'][0]
    design[1]['active'].append(dict(width, id='editable', condition='设计者自选参数'))
    objection = ('review_design', dict(decision='reconsider_attribution', explanation='自选驱动移入假设'))
    fix = ('correct_attribution', dict(active=[width], retired_ids=['editable'], moved_assumptions=['自选驱动']))
    p = provider(inspect, design, objection, fix, agree)
    plan, _ = await plan_requirements(p, request(), [])
    state = plan.design_brief.design_state
    assert [r.id for r in state.active] == ['width'] and not state.retired
    assert not json.loads(p._client.requests[-1]['messages'][-1]['content'])['design'].get('retired_ids')


@pytest.mark.parametrize('invalid', ['geometry', 'target_params', 'inspection', 'source', 'retired_ids', 'coverage'])
@pytest.mark.asyncio
async def test_attribution_correction_cannot_bypass_review_or_rewrite_design(invalid):
    inspect, design, agree = proposals()
    correction = dict(active=[dict(design[1]['active'][0])])
    if invalid == 'source':
        correction['active'][0]['quote'] = '没有这句话'
    elif invalid == 'retired_ids':
        correction['retired_ids'] = ['not_in_prior']
    elif invalid == 'coverage':
        agree[1]['coverage'] = {'width': ['unrelated']}
    else:
        field = 'dimensions' if invalid == 'geometry' else invalid
        correction[field] = {'width': 99}
    objection = ('review_design', dict(decision='reconsider_attribution', explanation='核对来源'))
    fix = ('correct_attribution', correction)
    p = provider(inspect, design, objection, fix, *([agree, agree] if invalid == 'coverage' else [fix]))
    with pytest.raises(ValueError):
        await plan_requirements(p, request(), [])
    assert len(p._client.requests) == (6 if invalid == 'coverage' else 5)
    schema = p._client.requests[3]['tools'][0]['function']['parameters']
    assert set(schema['properties']) == {'active', 'retired_ids', 'moved_assumptions'}


@pytest.mark.asyncio
async def test_attribution_correction_cannot_solicit_new_user_or_catalog_inputs():
    inspect, design, agree = proposals()
    p = provider(inspect, design, ('review_design', dict(decision='reconsider_attribution', explanation='核对来源')),
                 ('lookup_standard_part', dict(designation='M6')),
                 ('ask_design_question', dict(question='请确认设计假设')),
                 ('correct_attribution', dict(active=design[1]['active'])), agree)
    refs = {}
    with pytest.raises(ValueError):
        await plan_requirements(p, request(), [], references=refs)
    assert not refs and len(p._client.requests) == 5


@pytest.mark.asyncio
async def test_repeated_construction_conflicts_do_not_enable_attribution_correction():
    inspect, design, _ = proposals()
    objection = ('review_design', dict(decision='reconsider_design', explanation='方案违反约束'))
    p = provider(inspect, design, objection, design, objection)
    with pytest.raises(RequirementBindingError) as exc:
        await plan_requirements(p, request(), [])
    assert exc.value.code == 'design_review_conflict' and len(p._client.requests) == 5


@pytest.mark.parametrize('decision', ['reconsider_design', 'reconsider_attribution', 'reconsider_inspection'])
@pytest.mark.asyncio
async def test_unresolved_attribution_stops_without_further_replanning(decision):
    """Published workflows retain the original agreement protocol."""
    inspect, design, _ = proposals()
    p = provider(inspect, design,
                 ('review_design', dict(decision='reconsider_attribution', explanation='修改来源')),
                 ('correct_attribution', dict(active=design[1]['active'])),
                 ('review_design', dict(decision=decision, explanation='复核不通过')))
    with pytest.raises(RequirementBindingError) as caught:
        await plan_requirements(p, request(), [], collaborative=False)
    assert caught.value.code == 'design_review_conflict'
    assert caught.value.details == {'decision': decision} and len(p._client.requests) == 5


@pytest.mark.asyncio
async def test_attribution_is_followed_by_independent_inspection_when_needed():
    inspect, design, agree = proposals()
    objection = dict(decision='reconsider_inspection', explanation='核对坐标系')
    issue = dict(requirement_ids=['width'], obligation_ids=['measure'], problem='基准轴待核对',
                 evidence_needed='核验 Y 向尺寸')
    p = provider(inspect, design,
                 ('review_design', dict(decision='reconsider_attribution', explanation='修改来源')),
                 ('correct_attribution', dict(active=design[1]['active'])),
                 ('review_design', dict(**objection, issues=[dict(issue, requirement_ids=['stale'])])),
                 ('review_design', dict(**objection, issues=[issue])), inspect, agree)
    plan, _ = await plan_requirements(p, request(), [])
    context = json.loads(p._client.requests[6]['messages'][1]['content'])
    assert context['review_history'][-1]['issues'] == [issue]
    assert plan.design_brief.design_state.active[0].id == 'width'


@pytest.mark.asyncio
async def test_redacted_draft_does_not_advertise_a_corrupted_checkpoint(monkeypatch):
    from unittest.mock import AsyncMock

    @asynccontextmanager
    async def transaction(*args, **kwargs):
        yield None

    event = AsyncMock()
    monkeypatch.setattr(planning, 'tenant_transaction', transaction)
    monkeypatch.setattr(planning, 'append_workflow_event', event)
    monkeypatch.setattr(planning, '_stored_agent_step_result', AsyncMock(return_value=None))
    inspect, design, agree = proposals()
    design[1]['dimensions']['token'] = 25
    task = request()
    await plan_requirements(provider(inspect, design, agree), task, [],
                            save_draft=lambda draft: planning._save_review_draft(task, draft))
    assert set(event.await_args.kwargs['payload']) == {'step_key', 'revision'}


@pytest.mark.asyncio
async def test_distinct_submission_errors_can_be_corrected_within_the_same_budget():
    inspect, design, agree = proposals()
    bad_source, *_ = proposals()
    bad_source[1]['obligations'][0]['quote'] = '板宽49mm'
    bad_tolerance, *_ = proposals()
    bad_tolerance[1]['obligations'][0]['measurements'][0]['comparison']['tolerance_plus'] = 0.4
    p = provider(bad_source, bad_tolerance, inspect, design, agree)
    plan, _ = await plan_requirements(p, request(), [])
    correction = json.loads(p._client.requests[2]['messages'][-1]['content'])
    assert 'requirement_tolerance_unbound' in correction['validation_error']
    assert len(p._client.requests) == 5
    check, = plan.design_brief.acceptance.checks
    assert check.comparison.value == 50 and not check.comparison.tolerance_plus

    text = '板宽50mm，允许上偏差0.4mm'
    inspect, design, agree = proposals(text=text)
    probe = inspect[1]['obligations'][0]['measurements'][0]
    probe['comparison'].update(tolerance_plus=0.4, tolerance_source_refs=['t1'])
    probe['tolerance_quotes'] = {'t1': '允许上偏差0.4mm'}
    p = provider(inspect, design, agree)
    plan, _ = await plan_requirements(p, request(text), [])
    audit = json.loads(p._client.requests[-1]['messages'][1]['content'])
    assert audit['inspection']['obligations'][0]['tolerance_quotes'] == [probe['tolerance_quotes']]
    assert audit['kernel_checks'][0]['comparison']['tolerance_plus'] == 0.4
    assert plan.design_brief.acceptance.checks[0].comparison.tolerance_source_refs == ('t1',)

    for legacy, calls in ((True, 2), (False, 3)):
        p = provider(bad_source, bad_tolerance, bad_source)
        with pytest.raises(ValueError):
            await plan_requirements(p, request(), [], collaborative=not legacy)
        assert len(p._client.requests) == calls


@pytest.mark.asyncio
async def test_budgeted_draft_retry_reuses_only_matching_inputs_and_requires_fresh_review(monkeypatch):
    from app.config import settings
    from app.contracts.provider_budget import ProviderBudgetError

    saved = []

    async def save(draft):
        saved.append(json.loads(draft.model_dump_json()))

    monkeypatch.setattr(settings, 'agent_max_normal_tool_calls', 3)
    inspect, design, agree = proposals()
    task = request()
    objection = ('review_design', dict(decision='reconsider_inspection', explanation='核对基准'))
    p = provider(inspect, design, objection)
    with pytest.raises(ProviderBudgetError) as stopped:
        await plan_requirements(p, task, [], save_draft=save)
    assert stopped.value.code == 'planning_budget_exhausted'
    assert len(p._client.requests) == 3
    assert [row['next_action'] for row in saved] == ['review', 'revise']
    initial, draft = saved
    retry = task.model_copy(update={'workflow_run_id': uuid4()})
    for change in ({'objective':'改为宽60'}, {'expected_base_revision_id':uuid4()},
                   {'expected_state_version': 6}):
        with pytest.raises(ValueError, match='does not match'):
            await plan_requirements(provider(), retry.model_copy(update=change), [], resume=draft)
    with pytest.raises(ValueError, match='differ from their review'):
        await plan_requirements(provider(), retry, [], resume={
            **draft, 'design':dict(draft['design'], dimensions={'width':60})})
    p = provider(inspect, agree)
    saved.clear()
    plan, _ = await plan_requirements(p, retry, [], resume=draft, save_draft=save)
    assert saved[0] == draft
    assert len(p._client.requests) == 2
    assert json.loads(p._client.requests[0]['messages'][1]['content'])['previous_inspection']
    assert plan.design_brief.design_state.coverage == {'width': ('measure',)}

    # An interruption after submitting a new pair only needs the independent audit.
    p = provider(agree)
    await plan_requirements(p, retry, [], resume=initial)
    assert len(p._client.requests) == 1


@pytest.mark.asyncio
async def test_reviewers_can_page_verified_inventory_without_execution_authority():
    inspect, design, agree = proposals()
    state = dict(objects=[dict(name='Box', type_id='Part::Box'), dict(name='Plate', type_id='Part::Box')])
    query = ('freecad_inspect', dict(fields=['inventory'], offset=1, limit=1))
    p = provider(query, inspect, design, query, agree)
    await plan_requirements(p, request(operation='modify', modeling_backend='freecad'), [],
                            base_state=state, document={})
    for i in (1, 4):
        reply = p._client.requests[i]['messages'][-1]
        assert reply['role'] == 'tool'
        assert json.loads(reply['content'])['inventory']['items'][0]['name'] == 'Plate'
    for turn in p._client.requests:
        assert {t['function']['name'] for t in turn['tools'] if t['function']['name'].startswith('freecad')} == {'freecad_inspect'}
    p = provider(*proposals())
    await plan_requirements(p, request(), [])
    assert not any(t['function']['name'] == 'freecad_inspect' for turn in p._client.requests for t in turn['tools'])


@pytest.mark.asyncio
async def test_manual_edit_history_uses_only_checks_bound_to_the_revision():
    from unittest.mock import AsyncMock, Mock
    from app.services.revision_validation import revision_design_history

    revision = uuid4()
    edit = dict(expected_state_sha256='a' * 64, parameter_updates=[dict(parameter_id='Box.Length', value=32)])
    change = dict(kind='parameter_updates', status='passed', quantity='Box.Length', before=25, after=32)
    hashes = dict(base='a' * 64, candidate='b' * 64)
    manifest = dict(artifacts=[dict(artifact_kind='state', sha256=hashes['candidate'])])
    result = Mock()
    result.mappings.return_value.one_or_none.return_value = dict(
        manifest=manifest, request_payload=dict(structured_modification=edit))
    conn = SimpleNamespace(execute=AsyncMock(return_value=result))
    args = conn, uuid4(), uuid4(), revision
    assert (await revision_design_history(*args))[1] == [('edit', edit)]
    manifest['validation'] = dict(modification_state_sha256=hashes, modification_checks=[change])
    assert (await revision_design_history(*args))[1] == [
        ('edit', dict(edit, revision_id=str(revision), verified_parameter_changes=[change]))]
    for key in ('base', 'candidate'):
        saved, hashes[key] = hashes[key], 'c' * 64
        with pytest.raises(ValueError, match='parameter history'):
            await revision_design_history(*args)
        hashes[key] = saved


@pytest.mark.asyncio
async def test_modification_keeps_construction_out_of_user_targets_and_history():
    from app.freecad.operation_generator import FreeCADOperationGenerator
    from app.models.schemas import ModificationPlan
    from app.workflows.agent_v2 import _expected_geometry_dimensions
    from tests.test_freecad_operation_generator import _provenance, _valid_plan

    original, _ = await plan_requirements(provider(*proposals()), request(), [])
    previous = original.design_brief.design_state
    for source, text, width in [('t2', '把板宽加到60毫米', 60), ('t3', '撤销加宽，其他不变', 50)]:
        turns = proposals(width, source=source, text=text)
        turns[1][1].update(dimensions={'width': width, 'rib_height': 8}, strategy='背面加强',
                           assumptions=['加强筋高8毫米'], features=['增加加强筋'])
        req = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
        mod, _ = await plan_requirements(provider(*turns), req, [], previous=previous)
        wire = mod.model_dump(mode='json')
        mod = ModificationPlan.model_validate(wire)
        built = DurableAgentPlanner().compose_modification(text, mod, expected_base_revision_id=req.expected_base_revision_id)
        assert built.design_brief.functional_requirements == [f'板宽 {width} mm']
        assert built.design_brief.assumptions == ['加强筋高8毫米']
        assert '加强筋高8毫米' in CodeGenerator._request_context(mod, [])
        client = ProviderTurns([call('freecad_execute', _valid_plan())])
        generator = FreeCADOperationGenerator(client=client, provenance_reader=_provenance)
        await generator.generate(plan=built, requirements=wire, base_state=None, output_formats=('step', 'stl'))
        native = json.loads(client.requests[0]['messages'][-1]['content'])['requirements']
        assert 'retired' not in native['design_state']
        assert native['design_choices']['dimensions']['rib_height'] == 8
        assert native['design_choices']['strategy'] == '背面加强'
        assert not mod.target_params
        assert _expected_geometry_dimensions(wire, wire['acceptance']) == {'y': width}
        assert mod.design_state.active[0].values_mm == {'width': width}
        assert mod.design_state.retired[-1] == previous.active[0]
        previous = mod.design_state
    legacy = ModificationPlan(description='原方案', modification_type='redesign')
    assert 'design_choices' not in legacy.model_dump() and 'design_choices' not in legacy.model_json_schema()['properties']


@pytest.mark.asyncio
async def test_internal_review_conflict_never_turns_into_a_user_decision():
    inspect, design, _ = proposals()
    objection = ('review_design', dict(decision='reconsider_inspection', explanation='无法验证该局部结构'))
    p = provider(inspect, design, objection, inspect, objection)
    with pytest.raises(RequirementBindingError) as caught:
        await plan_requirements(p, request(), [])
    assert caught.value.code == 'design_review_conflict'
    assert caught.value.details == {'decision': 'reconsider_inspection'}
    assert 'unverified' in p._client.requests[3]['messages'][-1]['content']
    question = ('review_design', dict(decision='clarify', explanation='要调整哪个零件的宽度？'))
    result, _ = await plan_requirements(provider(inspect, design, question), request(), [])
    assert result.question == question[1]['explanation']


@pytest.mark.asyncio
async def test_revision_has_stable_ids_and_explicit_edits_are_historical_only():
    first, _ = await plan_requirements(provider(*proposals()), request(), [])
    prior = first.design_brief.design_state
    text = '在参数修改的基础上，再加宽一毫米'
    revised = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
    turns = proposals(61, text=text, source='t3')
    turns[1][1].update(manufacturing_profile={'process': 'fdm', 'material': 'PETG'})
    update, _ = await plan_requirements(provider(*turns), revised, [], previous=prior,
                                        prior_edits=[('edit', {'width': 60})])
    assert update.design_state.retired == prior.active
    assert update.design_state.inputs[1].role == 'edit'
    assert update.design_state.active[0].values_mm == {'width': 61}
    assert update.manufacturing_profile.material == 'PETG'
    context = CodeGenerator._request_context(update, [{'role': 'user', 'content': '板宽50mm'}])
    assert '61' in context and '50mm' not in context and '60' not in context


@pytest.mark.parametrize('invalid', ['source', 'coverage', 'tolerance', 'tolerance_quote', 'file_only'])
@pytest.mark.asyncio
async def test_unbound_inspection_never_dispatches_cad(invalid):
    turns = proposals()
    item = turns[0][1]['obligations'][0]
    if invalid == 'source':
        item['quote'] = '板宽60mm'
    elif invalid == 'coverage':
        turns[-1][1]['coverage'] = {'width': ['ghost']}
    elif invalid == 'file_only':
        item.pop('measurements')
        item.update(evidence='file', formats=['step'])
    else:
        probe = item['measurements'][0]
        probe['comparison'].update(tolerance_plus=20, tolerance_source_refs=['t1'])
        if invalid == 'tolerance_quote':
            probe.update(tolerance_quotes={'t1': '+20'})
    attempts = [*turns, turns[-1]] if invalid == 'coverage' else [turns[0], turns[0]]
    with pytest.raises(ValueError):
        await plan_requirements(provider(*attempts), request(), [])


@pytest.mark.asyncio
async def test_dxf_continuation_uses_source_artifact_and_real_circle_measurement(tmp_path):
    import ezdxf
    from sandbox.geometry_validation import validate_geometry_files

    text = '中心圆直径改为8毫米'
    turns = proposals(8, text=text)
    dims = {'circle_count': 1, 'circle_1_diameter': 8, 'circle_1_x': 0, 'circle_1_y': 0}
    item = turns[0][1]['obligations'][0]
    item.pop('measurements')
    item.update(evidence='drawing', drawing_keys=list(dims), condition=text)
    turns[0][1]['drawing_dimensions'] = dims
    turns[0][1].update(drawing_purpose='linework')
    turns[1][1].update(part_type='profile_2d', drawing_purpose='linework')
    turns[1][1]['active'][0].update(condition=text, values_mm={'diameter': 8})
    req = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
    p = provider(*turns)
    mod, formats = await plan_requirements(p, req, [], base_formats={'dxf'})
    review = json.loads(p._client.requests[-1]['messages'][1]['content'])
    assert review['kernel_checks'] == [] and review['inspection']['drawing_dimensions'] == dims
    assert review['drawing_kernel_checks'] == {'expected_dimensions_mm': dims, 'drawing_checks': []}
    assert formats == ('dxf',)
    assert DurableAgentPlanner().compose_modification(text, mod, expected_base_revision_id=req.expected_base_revision_id,
                                                       output_formats=formats).model_kind == 'profile_2d'
    assert 'diameter' in CodeGenerator._request_context(mod, [])
    for circle, expected in ((None, 'failed'), ((55, 25, 4), 'failed'), ((50, 25, 3), 'failed'), ((50, 25, 4), 'passed')):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        model.add_lwpolyline([(0, 0), (100, 0), (100, 50), (0, 50)], close=True)
        if circle:
            model.add_circle(circle[:2], circle[2])
        path = tmp_path / 'part.dxf'
        doc.saveas(path)
        report = validate_geometry_files([dict(role='artifact-00', format='dxf', path=str(path))],
                                         expected_dimensions=mod.design_state.drawing_dimensions)
        assert report['outcome'] == expected, report['issues']


@pytest.mark.asyncio
async def test_dxf_rejects_unsupported_geometry_keys():
    inspect = proposals()[0]
    item = inspect[1]['obligations'][0]
    item.pop('measurements')
    dimensions = {'hiddenFeature': 8, 'dxf_min_x': 0, 'svg_max_y': 12}
    item.update(evidence='drawing', drawing_keys=list(dimensions))
    inspect[1].update(drawing_purpose='linework', drawing_dimensions=dimensions)
    with pytest.raises(ValueError, match='Unsupported') as rejected:
        await plan_requirements(provider(inspect, inspect), request(), [])
    assert all(name in str(rejected.value) for name in dimensions)


def test_visual_coverage_requires_every_id_and_supported_evidence():
    state = dict(active=[dict(id='a')], obligations={'check': dict(evidence='geometry')})
    for coverage in ({}, {'a': 'indeterminate'}, {'b': 'passed'}):
        with pytest.raises(ValueError):
            verify_visual_coverage(state, SimpleNamespace(is_match=True, coverage=coverage))
    state['obligations']['check']['evidence'] = 'unverified'
    with pytest.raises(ValueError):
        verify_visual_coverage(state, SimpleNamespace(is_match=True, coverage={'a': 'passed'}))


def test_explicit_frame_selects_translated_location_without_shifting_world_coordinates():
    pattern = {'centers': [[5, 0]]}
    observations = [{'origin': [60, 30], 'center': [65, 30], 'axis': [0, 0, 1]}]
    assert not select_bores(pattern, observations, .001)
    assert select_bores(dict(pattern, center_frame='bounds_center'), observations, .001) == observations


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['files', 'contract', 'hash', 'source', 'missing', 'coverage', 'foreign'])
async def test_certification_requires_bound_files_measurements_and_review(invalid):
    from app.services.artifact_commit import CandidateSealVerificationError, canonical_sha256, verify_design_selection

    req = request()
    plan, formats = await plan_requirements(provider(*proposals()), req, [])
    brief = plan.design_brief.model_dump(mode='json')
    outputs = [dict(format=fmt, sha256=str(i) * 64) for i, fmt in enumerate(formats)]
    manifest = dict(id=uuid4(), manifest=dict(outputs=outputs))
    geometry = dict(outcome='passed', artifacts=[dict(i) for i in outputs],
                    acceptance=dict(contract_sha256=plan.design_brief.acceptance.digest()))
    visual = dict(outcome='passed', judgment=dict(is_match=True, coverage={'width': 'passed'}))
    rows = [dict(gate=gate, staging_manifest_id=manifest['id'], evidence=report, outcome='passed',
                 evidence_hash=canonical_sha256(report)) for gate, report in [('geometry', geometry), ('visual', visual)]]
    base = req.expected_base_revision_id
    verify_design_selection(brief, base, [manifest], rows)
    if invalid == 'files':
        outputs[0]['sha256'] = 'a' * 64
    elif invalid == 'contract':
        geometry['acceptance']['contract_sha256'] = 'a' * 64
        rows[0]['evidence_hash'] = canonical_sha256(geometry)
    elif invalid == 'hash':
        rows[0]['evidence_hash'] = 'a' * 64
    elif invalid == 'source':
        base = uuid4()
    elif invalid == 'missing':
        rows.pop()
    elif invalid == 'foreign':
        rows[1]['staging_manifest_id'] = uuid4()
    elif invalid == 'coverage':
        visual['judgment']['coverage'] = {}
        rows[1]['evidence_hash'] = canonical_sha256(visual)
    with pytest.raises(CandidateSealVerificationError):
        verify_design_selection(brief, base, [manifest], rows)


@pytest.mark.asyncio
@pytest.mark.parametrize('initial,expected_calls', [
    (dict(is_match=True), 2),
    (dict(is_match=False, issues=['缺孔']), 1),
    (dict(is_match=None, issues=['看不清']), 1),
    (dict(is_match=True, coverage={'width': 'failed'}), 1),
    (dict(is_match=True, coverage={'other': 'indeterminate'}), 1),
    (dict(is_match=True, coverage={'width': {'internal': 'private'}}), 1),
])
async def test_visual_review_only_retries_incomplete_positive_format(tmp_path, initial, expected_calls):
    from app.validation.durable_visual import DurableVisualValidator, ReviewEvidenceError

    requests = []

    async def create(**kwargs):
        requests.append(kwargs)
        payload = initial if len(requests) == 1 else dict(is_match=True, coverage={'width': 'passed'})
        message = SimpleNamespace(content=json.dumps(dict(confidence=.95, **payload)))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    judge = DurableVisualValidator(client=client, provenance_reader=lambda: {'model': 'controlled'})
    image = tmp_path / 'part.png'
    image.write_bytes(b'render')
    state = dict(active=[dict(id='width')], obligations={'measure': dict(evidence='geometry')})
    args = dict(objective='检查', design_brief=dict(design_state=state, verified_geometry={'evidence': [1]}),
                render_paths=(image,) * 4)
    if expected_calls == 2:
        judgment, _ = await judge.judge(**args)
        assert judgment.coverage == {'width': 'passed'}
    else:
        with pytest.raises(ReviewEvidenceError) as error:
            await judge.judge(**args)
        assert 'private' not in str(error.value)
    assert len(requests) == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize('complete', [True, False])
async def test_unparseable_review_uses_one_format_retry(tmp_path, complete):
    from app.validation.durable_visual import DurableVisualValidator, ReviewEvidenceError

    retry = dict(is_match=True, confidence=1, coverage={'width': 'passed'} if complete else {})
    outputs = iter(['{invalid', json.dumps(retry)])
    async def create(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=next(outputs)))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    image = tmp_path / 'part.png'
    image.write_bytes(b'render')
    validator = DurableVisualValidator(client=client, provenance_reader=lambda: {'model': 'controlled'})
    state = dict(active=[dict(id='width')], obligations={'measure': dict(evidence='geometry')})
    args = dict(objective='检查', render_paths=(image,) * 4,
                design_brief=dict(design_state=state, verified_geometry={'evidence': [1]}))
    if complete:
        judgment, _ = await validator.judge(**args)
        assert judgment.coverage == {'width': 'passed'}
    else:
        with pytest.raises(ReviewEvidenceError, match='incomplete_coverage'):
            await validator.judge(**args)


@pytest.mark.asyncio
async def test_numeric_requirement_cannot_pass_from_pixels_alone():
    turns = proposals()
    item = turns[0][1]['obligations'][0]
    item.pop('measurements')
    item.update(evidence='visible')
    with pytest.raises(ValueError, match='Numeric dimensions'):
        await plan_requirements(provider(*turns, turns[-1]), request(), [])


@pytest.mark.asyncio
async def test_measured_interface_can_disclose_unrequested_physical_tests_without_certifying_them():
    turns = proposals()
    turns[0][1]['obligations'][0].update(limitation_category='physical_performance',
                                         verification_notice='仅核对尺寸，承载能力未经验证')
    plan, _ = await plan_requirements(provider(*turns), request(), [])
    contract = plan.design_brief.acceptance
    assert contract.checks[0].required and not contract.verification_limits
    notice, = contract.verification_notices
    assert notice.status == 'unverified' and notice.message == '仅核对尺寸，承载能力未经验证'


@pytest.mark.asyncio
async def test_unverified_claim_has_source_and_cannot_be_certified():
    turns = proposals()
    item = dict(id='load', quote='承载能力', source_id='t1', condition='需实测承载能力',
                evidence='unverified', limitation_category='physical_performance')
    turns[0][1]['obligations'].append(item)
    turns[1][1]['active'].append(dict(id='load', quote=item['quote'], source_id='t1',
                                      condition=item['condition'], part_id='plate', feature_id='whole'))
    turns[2][1]['coverage']['load'] = ['load']
    req = request('板宽50mm，核实承载能力')
    plan, _ = await plan_requirements(provider(*turns), req, [])
    contract = plan.design_brief.acceptance
    assert contract.verification_limits == ('承载能力',) and contract.manual_review_only
    ref = contract.verification_notices[0].source_refs[0]
    assert req.objective[slice(*ref.source_span)] == ref.source_quote == '承载能力'


@pytest.mark.asyncio
@pytest.mark.parametrize('formats', [('step', 'stl'), ('stl', 'step')])
async def test_explicit_formats_survive_incomplete_proposal_and_context_roundtrip(formats):
    from app.services.operation_resolution import resolve_rest_generate_submission
    req = request(output_formats=formats)
    ctx = resolve_rest_generate_submission(base_revision_id=req.expected_base_revision_id,
                                           output_formats=list(formats)).operation_context
    assert 'output_formats_explicit' not in ctx.model_dump()
    req = req.model_copy(update={'operation_context': ctx.model_copy(update={'output_formats_explicit': True})})
    req = McadAgentWorkflowV2Request.model_validate(req.temporal_payload())
    inspection, design, review = proposals()
    planner = provider(inspection, ('submit_design', dict(design[1], output_formats=['step'])), design, review)
    plan, actual = await plan_requirements(planner, req, [])
    assert actual == plan.design_brief.design_state.output_formats == formats
    assert len(planner._client.requests) == 4


@pytest.mark.asyncio
async def test_automatic_delivery_honors_reviewed_single_format():
    turns = proposals()
    turns[0][1]['obligations'].append(dict(id='file', quote='只要STEP', source_id='t1',
                                             condition='导出STEP', evidence='file', formats=['step']))
    turns[1][1].update(output_formats=['step'])
    turns[1][1]['active'].append(dict(id='format', quote='只要STEP', source_id='t1',
                                      condition='只导出STEP', part_id='whole', feature_id='whole'))
    turns[2][1]['coverage']['format'] = ['file']
    plan, formats = await plan_requirements(provider(*turns), request('板宽50mm，只要STEP'), [])
    assert formats == plan.design_brief.design_state.output_formats == ('step',)


@pytest.mark.asyncio
async def test_invalid_typed_placement_returns_to_model_before_dispatch():
    from tests.test_freecad_agent_tools import generate
    from tests.test_freecad_operation_generator import _valid_plan

    invalid = _valid_plan()
    invalid['operations'].insert(-1, dict(op_id='move', action='property.set',
        args={'object': 'Body', 'property': 'Placement', 'value': '0,0,0'}))
    api = dict(op_id='api', source="document.addObject('Part::Box', 'Box')",
               objects=['Box'], formats=['fcstd', 'step', 'stl'])
    turns = ProviderTurns([call('freecad_execute', invalid, 'invalid')],
                          [call('freecad_execute_api', api, 'native')])
    result = await generate(turns)
    reply = next(row for row in turns.requests[-1]['messages'] if row['role'] == 'tool')
    assert 'Placement' in reply['content'] and json.loads(reply['content'])['executed'] is False
    assert result.provenance['execution_tool_call']['id'] == 'native'

    turns = ProviderTurns([call('freecad_execute_api', {**api, 'formats': ['fcstd', 'step']}, 'missing')],
                          [call('freecad_execute_api', api, 'native')])
    result = await generate(turns)
    diagnostic = next(row for row in turns.requests[-1]['messages'] if row.get('tool_call_id') == 'missing')
    assert 'stl' in diagnostic['content'] and json.loads(diagnostic['content'])['executed'] is False
    schema = next(t['function']['parameters'] for t in turns.requests[0]['tools']
                  if t['function']['name'] == 'freecad_execute_api')
    assert 'formats' in schema['required'] and 'default' not in schema['properties']['formats']
    assert result.provenance['execution_tool_call']['id'] == 'native'


@pytest.mark.asyncio
async def test_feature_evidence_keeps_declared_ownership_without_classifying_names():
    from app.geometry_ir.contracts import FeatureType
    from app.geometry_ir.planner import build_geometry_plan
    from app.validation.verification.evaluator import build_verification_targets

    for invalid in (dict(feature='blend', width=1), dict(feature='bore', equally_spaced=True),
                    dict(feature='bore', count=1, diameter=6, through=True, entrance='+z'),
                    dict(feature='outer_cylinder', depth=3), dict(feature='pocket', width=2),
                    dict(feature='projection', count=3, through=True)):
        with pytest.raises(ValueError):
            Measurement(kind='feature_pattern', comparison=dict(op='eq', value=1, unit='count'), pattern=invalid)
    Measurement(kind='feature_pattern', comparison=dict(op='eq', value=1, unit='count'),
                pattern=dict(feature='bore', count=1, diameter=6, through=False, entrance='-z'))
    Measurement(kind='feature_pattern', comparison=dict(op='eq', value=1, unit='count'),
                pattern=dict(feature='bore', count=1, centered=True, through=True, diameter=5))

    turns = proposals()
    turns[1][1]['active'][0].update(part_id='外壳', feature_id='内壁')
    plan, _ = await plan_requirements(provider(*turns), request(), [])
    plan.features = ['No bore, no shell.']
    plan.dimensions = {'hole_diameter': 99.0}
    plan.design_brief.acceptance_criteria = ['Not a single solid']
    projection = build_geometry_plan(plan)
    assert projection.features[0].feature_type == FeatureType.CUSTOM
    assert projection.features[0].parameters['part_id'] == '外壳'
    assert projection.features[0].parameters['feature_id'] == '内壁'
    assert projection.features[0].parameters['values_mm'] == {'width': 50}
    assert projection.features[0].target_refs == ('measure',)
    assert not build_verification_targets(plan)
    assert plan.design_brief.acceptance.checks[0].comparison.value == 50


@pytest.mark.asyncio
async def test_revise_design_then_relocate_component_pair_without_weakening_target():
    text = '两个零件留出2毫米间距，不能穿插'
    inspection, design, agree = proposals(2, text=text)
    gap = dict(kind='planar_gap', scope=dict(axis=[0,0,1], gap_datum_mm=[0,0,1]),
               comparison=dict(op='eq', value=2, unit='mm'))
    volume = dict(kind='interference_volume', comparison=dict(op='eq', value=0, unit='mm3'),
                  scope=dict(region_min_mm=[-5,-5,0], region_max_mm=[5,5,2]))
    item = inspection[1]['obligations'][0]
    item.update(gap_purpose='local_distance', measurements=[gap])
    with pytest.raises(ValueError, match='component_pair'):
        Obligation.model_validate(dict(item, gap_purpose='component_fit', measurements=[gap, volume]))
    regions = [dict(min_mm=[0,0,z], max_mm=[1,1,z+1]) for z in (-2,3)]
    volume['scope'] = dict(component_pair=regions)
    corrected = ('submit_inspection', {'obligations': [dict(item, gap_purpose='component_fit',
                                                            measurements=[gap, volume])]})
    agree[1]['gap_purposes'] = {'measure':'component_fit'}
    p = provider(inspection, design, ('review_design', dict(decision='reconsider_design', explanation='基准错误')),
                 design, ('review_design', dict(decision='reconsider_inspection', explanation='缺少整件求交')),
                 corrected, agree)
    plan, _ = await plan_requirements(p, request(text), [])
    first, second = plan.design_brief.acceptance.checks
    assert first.comparison.value == 2 and second.comparison.value == 0
    assert second.scope.model_dump(mode='json', exclude_none=True)['component_pair'] == regions
    for scope in (dict(component_pair=[regions[0]]*2), dict(component_pair=regions, region_min_mm=[0,0,0],
                                                          region_max_mm=[1,1,1])):
        with pytest.raises(ValueError):
            AcceptanceCheckV2.model_validate({**second.model_dump(), 'scope':scope})


@pytest.mark.asyncio
async def test_regional_box_does_not_turn_whole_volume_into_a_local_probe():
    inspection, design, agree = proposals()
    bad = dict(kind='volume', comparison=dict(op='eq', value=2, unit='mm3'),
               scope=dict(region_min_mm=[0,0,0], region_max_mm=[1,1,2]))
    wrong = ('submit_inspection', {'obligations':[dict(inspection[1]['obligations'][0], measurements=[bad])]})
    p = provider(wrong, inspection, design, agree)
    plan, _ = await plan_requirements(p, request(), [])
    assert 'volume cannot clip material' in p._client.requests[1]['messages'][-1]['content']
    assert [c.kind for c in plan.design_brief.acceptance.checks] == ['overall_dimension']


@pytest.mark.asyncio
async def test_independent_objections_can_refine_the_same_measurement_without_changing_design():
    text = '设计一个带 M4 安装孔的防水传感器外壳，适合 FDM 打印'
    ref = dict(source_id='t1', quote='带 M4 安装孔', condition='底座 M4 安装孔')
    active = dict(**ref, id='mount', part_id='base', feature_id='ears')
    design = ('submit_design', dict(description='传感器外壳', part_type='assembly', active=[active],
              features=['还有四个盖板孔及四个底座盲孔'], dimensions={'pitch': 63, 'clearance': 4.5},
              assumptions=['选用两个间隙通孔']))
    def inspect(*measurements):
        return 'submit_inspection', dict(obligations=[dict(**ref, id='openings',
            evidence='geometry' if measurements else 'unverified', measurements=measurements)])

    def objection(message):
        return 'review_design', dict(decision='reconsider_inspection', explanation=message)

    weak = dict(kind='hole_count', comparison=dict(op='ge', lower=1, unit='count'))
    bound = dict(kind='feature_pattern', comparison=dict(op='eq', value=1, unit='count'),
                 pattern=dict(feature='bore', count=2, diameter=4.5, through=True, centers=[[0,31.5],[0,-31.5]]))
    p = provider(inspect(), design, objection('核查安装孔'), inspect(weak),
                 objection('其他孔也会计入，需定位安装耳'), inspect(bound),
                 ('review_design', dict(decision='agree', explanation='已按来源复核', coverage={'mount':['openings']})))
    plan, _ = await plan_requirements(p, request(text), [])
    turns = [json.loads(s['messages'][1]['content']) for s in p._client.requests]
    assert 'proposed_construction' not in turns[0] and 'inspection' not in turns[1]
    assert all(turn['measurement_reference'] == turns[0]['measurement_reference'] for turn in turns)
    assert turns[2]['measurement_definitions'] == Measurement.model_fields['kind'].description
    # A label cannot locate geometry. Inspect exactly what the kernel will run,
    # including the empty selector in the intermediate proposal.
    assert 'kernel_checks' not in turns[0] and 'kernel_checks' not in turns[1]
    assert turns[2]['kernel_checks'][0]['binding_ref'] == 'kernel'
    assert turns[4]['kernel_checks'] == [dict(weak, check_id='openings-0', binding_ref='openings', scope={})]
    assert 'measurements' not in turns[4]['inspection']['obligations'][0]
    assert turns[6]['kernel_checks'][0]['pattern'] == bound['pattern']
    assert turns[6]['kernel_checks'][0]['check_id'] == plan.design_brief.acceptance.checks[0].check_id
    for revision in (turns[3], turns[5]):
        assert revision['proposed_construction']['features'] == design[1]['features']
        assert revision['proposed_construction']['assumptions'] == design[1]['assumptions']
    assert turns[5]['previous_inspection']['obligations'][0]['measurements'][0]['kind'] == 'hole_count'
    assert turns[5]['independent_objection'] == '其他孔也会计入，需定位安装耳'
    assert len(turns[5]['review_history']) == 2
    assert plan.design_brief.acceptance.checks[0].pattern.count == 2
    assert plan.design_brief.design_state.active[0].values_mm == {}

@pytest.mark.asyncio
@pytest.mark.parametrize('formats', [('svg',), ('dxf', 'svg')])
async def test_drawing_steps_collect_reviewed_files_and_measure_dxf(formats):
    turns = proposals()
    item = turns[0][1]['obligations'][0]
    item.pop('measurements')
    item.update(evidence='drawing', drawing_keys=['y'])
    turns[0][1]['drawing_dimensions'] = {'y': 50}
    turns[0][1].update(drawing_purpose='linework')
    turns[1][1].update(part_type='profile_2d', drawing_purpose='linework')
    plan, effective = await plan_requirements(provider(*turns), request(output_formats=formats), [])
    step, = DurableAgentPlanner().compose_generation('板宽50mm', plan, decomposition=None,
                                                      output_formats=effective).steps
    assert set(step.output_formats) == {'dxf', 'svg'}


@pytest.mark.asyncio
async def test_new_annotations_replan_without_reusing_unapproved_draft():
    saved = []
    async def save(draft):
        saved.append(draft.model_dump(mode='json'))
    task = request(operation='modify', modeling_backend='freecad', expected_state_version=7)
    base = {'revision_id': str(task.expected_base_revision_id), 'feature_annotations': []}
    await plan_requirements(provider(*proposals()), task, [], base_state=base, save_draft=save)
    annotated = dict(base, feature_annotations=[dict(kernel_name='Box', role='支撑板')])
    new = provider(*proposals())
    await plan_requirements(new, task, [], base_state=annotated, document={'features': [{'user_role':'支撑板'}]},
                            resume=saved[0])
    assert len(new._client.requests) == 3
    assert '支撑板' in new._client.requests[0]['messages'][1]['content']
    for missing in ({}, {'authority_digest': None}):
        unauthenticated = {k: v for k, v in saved[0].items() if k != 'authority_digest'}
        with pytest.raises(ValueError, match='authority'):
            await plan_requirements(provider(proposals()[-1]), task, [], base_state=base,
                                    resume={**unauthenticated, **missing})
    legacy = dict(saved[0], schema_version='review-draft.v1')
    del legacy['authority_digest']
    original = provider(proposals()[-1])
    await plan_requirements(original, task, [], base_state=base, resume=legacy)
    assert len(original._client.requests) == 1
    from unittest.mock import AsyncMock
    notice = AsyncMock()
    restarted = provider(*proposals())
    await plan_requirements(restarted, task, [], base_state=annotated, resume=legacy, on_replan=notice)
    notice.assert_awaited_once()
    assert len(restarted._client.requests) == 3
    with pytest.raises(ValueError, match="verified base"):
        await plan_requirements(provider(), task.model_copy(update={"expected_base_revision_id":uuid4()}),
                                [], base_state=annotated, resume=legacy, on_replan=notice)
    notice.assert_awaited_once()
    source = task.expected_base_revision_id
    candidate_task = task.model_copy(update={
        "expected_base_revision_id": uuid4(),
        "operation_context": SimpleNamespace(source_candidate_revision_id=source,
                                            requirement_basis=None, output_formats_explicit=False)})
    await plan_requirements(provider(*proposals()), candidate_task, [], base_state=annotated,
                            resume=legacy, on_replan=notice)
    assert notice.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('formats', [('svg',), ('dxf', 'svg'), ('dxf',)])
async def test_seal_requires_the_reviewed_dxf_even_when_only_svg_is_published(formats):
    from app.services.artifact_commit import CandidateSealVerificationError, canonical_sha256, verify_design_selection
    text = "一块高50毫米、没有内部开口的闭合切割轮廓"
    inspection, design, review = proposals(text=text)
    inspection[1].update(drawing_purpose='cut_profile', drawing_checks=['cut_profile'], drawing_dimensions={'y': 50, 'inner_loop_count': 0})
    obligation = inspection[1]['obligations'][0]
    obligation.pop("measurements")
    obligation.update(evidence="drawing", drawing_keys=["y", "inner_loop_count", "cut_profile"])
    design[1].update(part_type="profile_2d", drawing_purpose="cut_profile", output_formats=formats)
    req = request(text)
    planner = provider(inspection, design, review)
    plan, effective = await plan_requirements(planner, req, [])
    audit = json.loads(planner._client.requests[-1]['messages'][1]['content'])
    assert audit['drawing_kernel_checks'] == {
        'expected_dimensions_mm': {'y': 50, 'inner_loop_count': 0}, 'drawing_checks': ['cut_profile']}
    assert effective == formats
    brief = plan.design_brief.model_dump(mode='json')
    files = dict(dxf=dict(format='dxf',sha256='a'*64), svg=dict(format='svg',sha256='b'*64))
    manifest = dict(id=uuid4(),manifest=dict(outputs=[files[f] for f in formats],
        verification_outputs=[] if "dxf" in formats else [files["dxf"]]))
    geometry = dict(outcome='passed',artifacts=[dict(files['dxf'])],
                    expected_dimensions_mm={'y': 50, 'inner_loop_count': 0},drawing_checks=['cut_profile'])

    def seal():
        verify_design_selection(brief, req.expected_base_revision_id, [manifest], [
            dict(gate='geometry',staging_manifest_id=manifest['id'],evidence=geometry,outcome='passed',
                 evidence_hash=canonical_sha256(geometry))])
    if "svg" in formats:
        with pytest.raises(CandidateSealVerificationError):
            seal()
        geometry["artifacts"][0]["svg_sha256"] = "1"*64
        with pytest.raises(CandidateSealVerificationError):
            seal()
        geometry["artifacts"][0]["svg_sha256"] = files["svg"]["sha256"]
    # An older report with identical files could have certified just the bounds.
    for absent in (None, {}, {"holes": [[1, 2]]}):
        if absent is not None:
            geometry["artifacts"][0]["cut_measurements"] = absent
        with pytest.raises(CandidateSealVerificationError, match="cut"):
            seal()
    measurement = {"holes": []}
    geometry["artifacts"][0]["cut_measurements"] = measurement
    with pytest.raises(CandidateSealVerificationError, match="cut"):
        seal()
    measurement["inner_loop_count"] = 1
    with pytest.raises(CandidateSealVerificationError, match="cut"):
        seal()
    measurement["inner_loop_count"] = 0
    # Old contour measurements cannot attest hole identity or the
    # continuity of a rendered SVG, even with an unchanged file hash.
    with pytest.raises(CandidateSealVerificationError, match="cut"):
        seal()
    measurement["profile_version"] = CUT_PROFILE_VERSION
    if "svg" in formats:
        for count in (None, 0, 2):
            measurement["svg_contours"] = count
            with pytest.raises(CandidateSealVerificationError, match="cut"):
                seal()
        measurement["svg_contours"] = 1
    seal()
    if "dxf" not in formats:
        payload = manifest["manifest"]
        payload["outputs"].append(payload["verification_outputs"].pop())
        with pytest.raises(CandidateSealVerificationError, match="format"):
            seal()
        payload["verification_outputs"].append(payload["outputs"].pop())
    geometry["drawing_checks"] = []
    with pytest.raises(CandidateSealVerificationError):
        seal()
    geometry["drawing_checks"] = ['cut_profile']
    geometry["artifacts"] = [files['svg']]
    with pytest.raises(CandidateSealVerificationError):
        seal()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["下料用的板宽五十毫米", "按 50 mm 宽的外框切出这块板"])
async def test_cut_intent_requires_independent_agreement_and_bound_topology(text):
    inspection, design, review = proposals(text=text)
    item = inspection[1]["obligations"][0]
    item.pop("measurements")
    item.update(evidence="drawing", drawing_keys=["y"])
    inspection[1].update(drawing_dimensions={"y": 50})
    design[1].update(part_type="profile_2d")
    task = request(text)
    with pytest.raises(ValueError, match="drawing_purpose"):
        await plan_requirements(provider(inspection, inspection, design, review), task, [])
    inspection[1].update(drawing_purpose="cut_profile")
    with pytest.raises(ValueError, match="cut_profile"):
        await plan_requirements(provider(inspection, inspection), task, [])
    inspection[1].update(drawing_purpose="linework")
    design[1].update(drawing_purpose="cut_profile")
    with pytest.raises(ValueError, match="drawing_purpose"):
        await plan_requirements(provider(inspection, design, review, review), task, [])
    inspection[1].update(drawing_purpose="cut_profile", drawing_checks=["cut_profile", "rectangular_outline"],
                         drawing_dimensions={"side_short_mm": 50})
    item["drawing_keys"] = ["side_short_mm", "cut_profile", "rectangular_outline"]
    planner = provider(inspection, design, review)
    plan, _ = await plan_requirements(planner, task, [])
    assert plan.design_brief.design_state.drawing_purpose == "cut_profile"
    # A reviewer must know which coordinates are absolute and which are
    # offsets, even for an independent inspection written in another frame.
    for turn in (planner._client.requests[0], planner._client.requests[-1]):
        instructions = turn["messages"][0]["content"]
        assert all(key in instructions for key in ("min_x", "circle_1_x", "side_short_mm"))
        assert "bounding box center" in instructions


def test_cut_inventory_distinguishes_total_openings_from_circular_holes():
    from app.agent.requirements import Inspection, _validate_drawing
    from app.validation.durable_geometry import verify_drawing_evidence

    inspection, _, _ = proposals(text="一块有两个圆孔和一条矩形通槽的切割板")
    data = inspection[1]
    data.update(drawing_purpose="cut_profile", drawing_checks=["cut_profile"])
    obligation = data["obligations"][0]
    obligation.pop("measurements")
    obligation.update(evidence="drawing", drawing_keys=["cut_profile", "inner_loop_count", "circle_count"])

    def targets(total, circular):
        data["drawing_dimensions"] = {"inner_loop_count": total, "circle_count": circular}
        _validate_drawing(Inspection.model_validate(data))

    for pair in ((0, 0), (3, 2), (1, 1)):
        targets(*pair)
    for pair in ((-1, 0), (2.5, 2), (1, 2), (3, 1.5)):
        with pytest.raises(ValueError):
            targets(*pair)

    report = {"profile_version": CUT_PROFILE_VERSION, "holes": [[1, 2, 3], [4, 5, 6]]}

    def verify(**targets):
        verify_drawing_evidence([{"format": "dxf", "cut_measurements": report}],
                                svg_sha256=None, checks=["cut_profile"], dimensions=targets)

    with pytest.raises(ValueError):
        verify(circle_count=2)
    with pytest.raises(ValueError):
        verify(inner_loop_count=3)
    report["inner_loop_count"] = 2
    verify(circle_count=2)
    report["inner_loop_count"] = 3
    verify(inner_loop_count=3, circle_count=2)
    with pytest.raises(ValueError):
        verify(inner_loop_count=3, circle_count=3)
    report["inner_loop_count"] = 1
    with pytest.raises(ValueError):
        verify(inner_loop_count=1)


def test_inspection_tool_and_runtime_agree_on_evidence_payloads():
    from jsonschema import Draft202012Validator
    from app.agent.requirements import Inspection

    validator = Draft202012Validator(Inspection.model_json_schema())
    source = dict(id="plate", source_id="t1", quote="切割板", condition="切割板")
    file = dict(source, evidence="file", formats=["svg", "dxf"])
    drawing = dict(source, evidence="drawing", drawing_keys=["cut_profile", "inner_loop_count"])

    def proposal(row):
        return dict(obligations=[row], drawing_purpose="cut_profile", drawing_checks=["cut_profile"],
                    drawing_dimensions={"inner_loop_count": 0})

    geometry = proposals()[0][1]["obligations"][0]
    category = dict(limitation_category="manufacturing_process")
    notice = dict(category, verification_notice="加工偏差需要单独实测")
    for row in (file, drawing, dict(drawing, formats=[]), dict(file, drawing_keys=[]),
                dict(drawing, verification_notice=None, limitation_category=None),
                dict(geometry, **notice), dict(source, evidence="unverified", **category)):
        validator.validate(proposal(row))
        Inspection.model_validate(proposal(row))
    for row in (dict(drawing, formats=["dxf"]), dict(file, drawing_keys=["cut_profile"]),
                dict(drawing, **notice), dict(file, **category), dict(geometry, **category),
                dict(geometry, verification_notice="请实测"), dict(source, evidence="unverified", **notice),
                dict(source, evidence="drawing"), dict(source, evidence="file"),
                dict(source, evidence="geometry"), dict(source, evidence="solid_count"),
                dict(drawing, evidence="unverified"), dict(file, evidence="visible")):
        with pytest.raises(ValueError):
            Inspection.model_validate(proposal(row))
        assert not validator.is_valid(proposal(row)), row


def test_sealing_recomputes_frozen_dimensions_from_the_cut_inventory():
    from app.validation.durable_geometry import verify_drawing_evidence

    measurements = dict(profile_version=CUT_PROFILE_VERSION, side_short_mm=36, side_long_mm=72, inner_loop_count=2,
                        holes=[[71, 11, 6], [71, 27, 8]])
    bounds = dict(x_min=35, x_max=107, y_min=1, y_max=37, z_min=0, z_max=0)
    dims = dict(side_long_mm=72, side_short_mm=36, circle_count=2, circle_1_diameter=6,
                circle_2_diameter=8, circle_2_x=0, circle_1_y=-8)

    def seal(values, box=bounds):
        verify_drawing_evidence([dict(format="dxf", cut_measurements=values, bounds_mm=box)],
                                svg_sha256=None, checks=["cut_profile", "rectangular_outline"], dimensions=dims)

    seal(measurements)
    # A semicircle inferred from a polyline can land on the opposite side
    # of the exact axis by one representable spacing. Replaying must keep
    # kernel-coincident centres in Y order even with just one frozen X.
    from math import nextafter, inf
    seal(dict(measurements, holes=[[71, 27, 8], [nextafter(71., inf), 11, 6]]))
    with pytest.raises(ValueError, match='current contour measurements'):
        seal(dict(measurements, profile_version=3))
    for wrong in (dict(side_long_mm=71), dict(side_short_mm=35), dict(holes=[[71, 11, 8], [71, 27, 6]]),
                  dict(holes=[[71, 11, 6], [72, 27, 8]]), dict(holes=[[71, 12, 6], [71, 27, 8]])):
        with pytest.raises(ValueError):
            seal(dict(measurements, **wrong))
    with pytest.raises(ValueError):
        seal(measurements, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("drawing", [False, True])
@pytest.mark.parametrize("phase", ["review", "revise"])
async def test_signed_old_review_rounds_resume_or_require_fresh_drawing_purpose(drawing, phase):
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from app.execution.canonical import canonical_sha256

    inspect, design, agree = proposals()
    if drawing:
        inspect[1].update(drawing_purpose='linework', drawing_dimensions={'y':50})
        obligation = inspect[1]['obligations'][0]
        obligation.pop('measurements')
        obligation.update(evidence='drawing', drawing_keys=['y'])
        design[1].update(part_type='profile_2d', drawing_purpose='linework', output_formats=['dxf'])
    task = request(expected_state_version=7)
    objection = ('review_design', dict(decision='reconsider_inspection', explanation='复核基准'))
    saved = []

    async def keep(draft):
        saved.append(draft.model_dump(mode='json'))

    await plan_requirements(provider(inspect, design, objection, inspect, agree), task, [], save_draft=keep)
    row = next(item for item in saved if item["next_action"] == phase)
    # The two v1 wire shapes differ by presence of drawing_purpose on both records.
    merged = deepcopy(row)
    merged['schema_version'] = 'review-draft.v1'
    for issue in merged['history']:
        issue.pop('proposal_version', None)
    current = provider(*([inspect] if phase == 'revise' else []), agree)
    await plan_requirements(current, task, [], resume=merged)
    assert len(current._client.requests) == (2 if phase == 'revise' else 1)

    old = deepcopy(merged)
    old.pop('authority_digest')
    for role in ('design', 'inspection'):
        old[role].pop('drawing_purpose')
    if phase == 'revise':
        old['history'][-1]['proposal_digest'] = canonical_sha256([old['design'], old['inspection'], old['catalog']])
        changed = deepcopy(old)
        changed['design']['description'] = '不在审核内的修改'
        with pytest.raises(ValueError, match='differ from their review'):
            await plan_requirements(provider(), task, [], resume=changed, on_replan=AsyncMock())
    notice = AsyncMock()
    turns = [inspect, design, agree] if drawing else ([inspect, agree] if phase == 'revise' else [agree])
    fresh = provider(*turns)
    saved.clear()
    plan, _ = await plan_requirements(fresh, task, [], resume=old, on_replan=notice, save_draft=keep)
    assert plan.design_brief.design_state.coverage == {'width': ('measure',)}
    assert len(fresh._client.requests) == len(turns)
    if drawing:
        notice.assert_awaited_once_with('drawing_purpose_required')
        assert saved[0]['history'] == [] and saved[0]['design']['drawing_purpose'] == 'linework'
    else:
        notice.assert_not_awaited()
        if phase == 'revise':
            with pytest.raises(RequirementBindingError, match='同一方案'):
                await plan_requirements(provider(inspect, objection), task, [], resume=old)
    assert row['schema_version'] == 'review-draft.v2'


@pytest.mark.asyncio
async def test_drawing_edit_can_replace_inherited_formats_but_never_explicit_ones():
    text = "中心圆不动，改成仅交付矢量 SVG"
    inspect, design, agree = proposals(text=text)
    inspect[1].update(drawing_purpose='linework', drawing_dimensions={'circle_count':1})
    item = inspect[1]['obligations'][0]
    item.pop('measurements')
    item.update(evidence='drawing', drawing_keys=['circle_count'])
    inspect[1]['obligations'].append(dict(item, id='deliver', evidence='file', drawing_keys=[], formats=['svg']))
    design[1].update(drawing_purpose='linework', output_formats=['svg'], part_type='profile_2d')
    agree[1]['coverage']['width'].append('deliver')
    task = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
    with pytest.raises(ValueError, match="format_changes"):
        await plan_requirements(provider(inspect, design, agree, agree), task, [], base_formats=['dxf','svg'])
    agree[1]['format_changes'] = dict(dxf=dict(source_id='t1', quote=text, reason='只交付 SVG'))
    planner = provider(inspect, design, agree)
    mod, formats = await plan_requirements(planner, task, [], base_formats=['dxf','svg'])
    assert formats == mod.design_state.output_formats == ('svg',)
    assert json.loads(planner._client.requests[-1]['messages'][1]['content'])['removed_formats'] == ['dxf']
    # Source t1 is a historical user edit and cannot grant authority now.
    with pytest.raises(ValueError, match="current input"):
        await plan_requirements(provider(inspect, design, agree, agree), task, [],
                                prior_edits=[('user', text)], base_formats=['dxf','svg'])
    assert set(json.loads(planner._client.requests[0]['messages'][1]['content'])['prior_formats']) == {'dxf','svg'}
    explicit = task.model_copy(update={'output_formats':('dxf',)})
    with pytest.raises(ValueError, match='formats'):
        await plan_requirements(provider(inspect, design, design), explicit, [], base_formats=['dxf','svg'])


@pytest.mark.asyncio
async def test_inherited_public_formats_come_from_the_approved_design_not_stored_verification_files():
    def drawing(text, source, outputs):
        inspection, design, agree = proposals(text=text, source=source)
        inspection[1].update(drawing_purpose='linework', drawing_dimensions={'circle_count': 1})
        item = inspection[1]['obligations'][0]
        item.pop('measurements')
        item.update(evidence='drawing', drawing_keys=['circle_count'])
        design[1].update(drawing_purpose='linework', output_formats=outputs, part_type='profile_2d')
        return provider(inspection, design, agree)

    original = '一个圆的线稿，只交付 SVG。'
    initial, _ = await plan_requirements(drawing(original, 't1', ['svg']), request(original), [])
    text = '把圆移到原点，其他不变。'
    task = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
    plan, formats = await plan_requirements(drawing(text, 't2', []), task, [],
        previous=initial.design_brief.design_state, base_formats=['dxf', 'svg'])
    assert formats == plan.design_state.output_formats == ('svg',)


@pytest.mark.asyncio
async def test_added_public_source_requires_independent_file_coverage():
    text = "保留矢量预览，另交可编辑图纸"
    inspection, design, review = proposals(text=text)
    inspection[1].update(drawing_purpose="linework", drawing_dimensions={"circle_count": 1})
    item = inspection[1]["obligations"][0]
    item.pop("measurements")
    item.update(evidence="drawing", drawing_keys=["circle_count"])
    delivery = dict(item, id="delivery", evidence="file", drawing_keys=[], formats=["svg"])
    inspection[1]["obligations"].append(delivery)
    design[1].update(drawing_purpose="linework", output_formats=["dxf", "svg"], part_type="profile_2d")
    review[1]["coverage"]["width"].append("delivery")
    review[1]["format_changes"] = dict(dxf=dict(source_id="t1", quote="另交可编辑图纸", reason="新增源图"))
    task = request(text, operation="modify", modeling_backend="cadquery", existing_code="pass")
    with pytest.raises(ValueError, match="file obligation"):
        await plan_requirements(provider(inspection, design, review, review), task, [], base_formats=["svg"])
    delivery["formats"].append("dxf")
    for collaborative in (True, False):
        plan, formats = await plan_requirements(provider(inspection, design, review), task, [],
                                                base_formats=["svg"], collaborative=collaborative)
        assert set(plan.design_state.output_formats) == set(formats) == {"svg", "dxf"}


@pytest.mark.asyncio
async def test_drawing_revision_audits_lost_and_changed_checks_against_current_sources():
    def drawing(text, source, dimensions, checks):
        inspection, design, agree = proposals(text=text, source=source)
        inspection[1].update(drawing_purpose='cut_profile', drawing_dimensions=dimensions, drawing_checks=checks)
        obligation = inspection[1]['obligations'][0]
        obligation.pop('measurements')
        obligation.update(evidence='drawing', condition=text, drawing_keys=[*dimensions, *checks])
        design[1].update(part_type='profile_2d', drawing_purpose='cut_profile', output_formats=['dxf'])
        design[1]['active'][0].update(condition=text, values_mm={})
        return inspection, design, agree

    initial = '切割图中一个直径 7 的孔，圆心比中心高 12，不标注。'
    dims = dict(circle_count=1, circle_1_y=12, circle_1_diameter=7)
    checks = ['cut_profile', 'no_annotations']
    plan, _ = await plan_requirements(provider(*drawing(initial, 't1', dims, checks)), request(initial), [])
    base = plan.design_brief.design_state

    async def edit(text, targets, rules, decisions):
        inspect, design, agree = drawing(text, 't2', targets, rules)
        if decisions is not None:
            agree[1]['drawing_changes'] = decisions
        task = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
        planner = provider(inspect, design, agree, agree)
        mod, _ = await plan_requirements(planner, task, [], previous=base)
        messages = [json.loads(x['messages'][1]['content']) for x in planner._client.requests]
        return mod.design_state, messages

    resize = '孔缩到直径 5，其他保持原样'
    changed = dict(circle_count=1, circle_1_diameter=5)
    approval = dict(source_id='t2', quote='孔缩到直径 5', reason='根据此次要求修改孔径')
    with pytest.raises(ValueError, match='drawing_changes'):
        await edit(resize, changed, checks, None)
    with pytest.raises(ValueError, match='drawing_changes'):
        await edit(resize, changed, checks, {'circle_1_diameter':approval})
    for invalid in [dict(approval, source_id='t1', quote=initial), dict(approval, quote='删除全部孔')]:
        with pytest.raises(ValueError, match='current input'):
            await edit(resize, {**dims, **changed}, checks, {'circle_1_diameter':invalid})

    current, messages = await edit(resize, {**dims, **changed}, checks, {'circle_1_diameter':approval})
    assert current.drawing_dimensions['circle_1_y'] == 12
    assert all(x['prior_drawing_targets']['dimensions'] == dims for x in messages)
    assert messages[2]['prior_drawing_targets']['checks'] == checks
    assert messages[2]['changed_drawing_keys'] == ['circle_1_diameter']
    for text, targets, keys in [
        ('改为允许标注并把孔移到中线', dict(dims, circle_1_y=0), ['circle_1_y','no_annotations']),
        ('取消孔和禁止标注的要求', dict(circle_count=0), [*dims,'no_annotations']),
    ]:
        changes = {k:dict(source_id='t2', quote=text, reason='本轮明确更改该约束') for k in keys}
        current, audited = await edit(text, targets, ['cut_profile'], changes)
        assert current.drawing_dimensions == targets and set(audited[2]['changed_drawing_keys']) == set(keys)
    current, audited = await edit('保留图形', dims, checks, None)
    assert current.drawing_dimensions == dims and audited[2]['changed_drawing_keys'] == []
    assert base.drawing_dimensions == dims
