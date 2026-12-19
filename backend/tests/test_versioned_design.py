"""Exercise actual planning tools. Only the external provider and persistence are replaced."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.code_gen import CodeGenerator
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.planner import Planner
from app.agent.requirements import Measurement, plan_requirements
from app.contracts.acceptance_v2 import AcceptanceCheckV2, RequirementBindingError
from app.contracts.feature_patterns import select_bores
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
    inspect, design, _ = proposals()
    p = provider(inspect, design,
                 ('review_design', dict(decision='reconsider_attribution', explanation='修改来源')),
                 ('correct_attribution', dict(active=design[1]['active'])),
                 ('review_design', dict(decision=decision, explanation='复核不通过')))
    with pytest.raises(RequirementBindingError) as caught:
        await plan_requirements(p, request(), [])
    assert caught.value.code == 'design_review_conflict'
    assert caught.value.details == {'decision': decision} and len(p._client.requests) == 5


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
    turns[1][1].update(part_type='profile_2d')
    turns[1][1]['active'][0].update(condition=text, values_mm={'diameter': 8})
    req = request(text, operation='modify', modeling_backend='cadquery', existing_code='pass')
    mod, formats = await plan_requirements(provider(*turns), req, [], base_formats={'dxf'})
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
    item.update(evidence='drawing', drawing_keys=['hiddenFeature'])
    inspect[1]['drawing_dimensions'] = {'hiddenFeature': 8}
    with pytest.raises(ValueError, match='Unsupported'):
        await plan_requirements(provider(inspect, inspect), request(), [])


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
async def test_numeric_requirement_cannot_pass_from_pixels_alone():
    turns = proposals()
    item = turns[0][1]['obligations'][0]
    item.pop('measurements')
    item.update(evidence='visible')
    with pytest.raises(ValueError, match='Numeric dimensions'):
        await plan_requirements(provider(*turns, turns[-1]), request(), [])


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
                    dict(feature='outer_cylinder', depth=3), dict(feature='pocket', width=2),
                    dict(feature='projection', count=3, through=True)):
        with pytest.raises(ValueError):
            Measurement(kind='feature_pattern', comparison=dict(op='eq', value=1, unit='count'), pattern=invalid)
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
