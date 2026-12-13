"""Exercise the real proposal compiler, immutable evidence and repair policy."""
import json

import pytest
from pydantic import ValidationError

from app.agent.durable_repair import decide_repair
from app.agent.planner import Planner, _planning_format, _validate_v2
from app.agent.solid_design import SolidDesign, compile_design, design_prompt
from app.freecad.operation_generator import _modeling_requirements
from app.validation.requirement_binding import design_constraints, extract_source_requirements, validate_requirement_bindings


def design(text, **proposal):
    sources = [dict(text=text, source_input_id='objective', source_kind='user',
                    acceptance_domain='solid', execution_scope='cad_geometry')]
    records, context = design_constraints(text, sources)
    raw = compile_design({'description': '零件', **proposal}, sources, records, context)
    plan = Planner._parse_plan_payload(raw)
    _validate_v2(plan.design_brief.acceptance, records)
    return plan


def test_proposal_keeps_tools_but_does_not_require_reprinting_an_acceptance_contract():
    schema = _planning_format(SolidDesign, 'submit_cad_plan', True, 'engineering-acceptance.v2')
    tools = {tool['function']['name'] for tool in schema['tools']}
    assert tools == {'submit_cad_plan', 'ask_design_question', 'lookup_standard_part'}
    assert 'AcceptanceCheck' not in json.dumps(schema)
    assert 'binding_ref' not in design_prompt({})
    with pytest.raises(ValidationError):
        design('长度 80 mm', acceptance={'checks': []})
    with pytest.raises(ValidationError):
        design('长度 80 mm', manufacturing_profile={'process': 'sla', 'material': 'invented'})
    with pytest.raises(ValidationError):
        design('长度 80 mm', verification_limits=['Still needs export'])


def test_known_measurements_are_frozen_without_model_repetition_or_override():
    text = '板60×40×5mm，中心一个直径8mm的通孔'
    plan = design(text, targets=[{'dimension': 'x', 'value': 800, 'quote': '60×40×5mm'}])
    contract = plan.design_brief.acceptance
    assert validate_requirement_bindings(text, contract)['status'] == 'bound'
    assert {'hole_count', 'hole_position', 'hole_diameter', 'hole_through', 'hole_depth'} <= {
        c.kind for c in contract.checks}
    assert sorted(c.comparison.value for c in contract.checks if c.kind == 'overall_dimension') == [5, 40, 60]
    frozen = plan.model_dump(mode='json')
    digest = contract.digest()
    payload = _modeling_requirements(frozen, text)
    assert 'acceptance' not in payload['design_brief']
    assert 'objective' not in payload['acceptance']
    assert len(payload['acceptance']['checks']) == len(contract.checks)
    assert contract.digest() == digest and frozen == plan.model_dump(mode='json')


def test_generic_units_and_count_are_distinct_and_feature_owners_stay_local():
    for diameter in (7, 19, 42):
        text = f'单位 mm。直径 {diameter} 的通孔'
        checks = design(text).design_brief.acceptance.checks
        assert [(c.kind, c.comparison.value) for c in checks] == [
            ('hole_diameter', diameter), ('hole_through', 1)]
    rows = extract_source_requirements('板中心凸台。另设中心孔，孔径5mm。')['requirements']
    assert sum(r['kind'] == 'hole_position' for r in rows) == 1


def test_local_features_do_not_become_whole_solid_measurements():
    text = '单实体底板长 60 mm。上面另设一体凸台，高 10 mm。'
    plan = design(text, features=['凸台高度10 mm'], targets=[
        {'dimension': 'x', 'quote': '长 60 mm', 'value': 60},
        {'dimension': 'solids', 'quote': '单实体', 'value': 1}])
    contract = plan.design_brief.acceptance
    assert contract.objective == text
    assert sorted((c.kind, c.comparison.value) for c in contract.checks) == [
        ('overall_dimension', 60), ('solid_count', 1)]
    assert plan.design_brief.acceptance_criteria == ['凸台高度10 mm']
    with pytest.raises(ValueError, match='exact original input'):
        design(text, targets=[{'dimension': 'y', 'quote': '宽 34 mm', 'value': 34}])


def test_free_design_does_not_need_invented_dimensions_or_an_exact_body_count():
    plan = design('设计一个带扭转曲面的花器，尺寸自定', assumptions=['高度暂定 140 mm'])
    (criterion,) = plan.design_brief.acceptance.checks
    assert criterion.kind == 'solid_count'
    assert criterion.comparison.op == 'ge' and criterion.comparison.lower == 1
    assert plan.design_brief.assumptions == ['高度暂定 140 mm']


def test_supplementary_measurement_requires_a_quoted_value_in_the_correct_units():
    text = '直径 4 cm 的车轮。'
    target = {'dimension': 'x', 'quote': '直径 4 cm', 'value': 40}
    plan = design(text, targets=[target])
    assert plan.design_brief.acceptance.checks[0].comparison.value == 40
    with pytest.raises(ValueError, match='including the value'):
        design(text, targets=[{**target, 'value': 4}])
    with pytest.raises(ValueError, match='including the value'):
        design('直径 40 mm 的车轮。', targets=[{**target, 'quote': '4', 'value': 4}])
    with pytest.raises(ValueError, match='including the value'):
        design(text, targets=[{'dimension': 'solids', 'quote': '车轮', 'value': 7}])


def test_server_tolerance_and_physical_verification_remain_authoritative():
    plan = design('防水，长度 60±0.2 mm', targets=[{'dimension': 'x', 'value': 60, 'quote': '60'}])
    contract = plan.design_brief.acceptance
    assert len(contract.checks) == 1
    assert contract.checks[0].comparison.tolerance_plus == .2
    assert contract.verification_limits and contract.verification_notices


def test_python_repairs_are_limited_and_renumbering_a_failure_is_not_progress():
    args = dict(category='user_code', error_code='api_execution_failed', repair_count=2,
                error_message='FreeCAD API failed: program.py:17 in build: ValueError: wrong shape',
                operation_id='one', runtime_error_type=None, seen_signatures=())
    assert not decide_repair(**args).repairable
    decision = decide_repair(**args, program_repair_limit=4)
    assert decision.repairable
    args.update(seen_signatures=(decision.signature,), operation_id='two', repair_count=3,
                error_message='FreeCAD API failed: program.py:9 in main: ValueError: wrong shape\nDesign objective: test')
    assert not decide_repair(**args, program_repair_limit=4).repairable
    args.update(error_message='FreeCAD API failed: AssertionError: measured volume differs')
    assert decide_repair(**args, program_repair_limit=4).repairable
    args.update(repair_count=4)
    assert not decide_repair(**args, program_repair_limit=4).repairable


@pytest.mark.parametrize(('text','dimension','value'), [
    ('开 3 个通孔。', 'x', 3),
    ('开 3 个通孔。', 'solids', 3),
    ('长度大于 60 mm', 'x', 60),
    ('长度在 60 到 80 mm 之间', 'x', 80),
    ('外径 4 millimeters', 'x', 4000),
    ('一个直径 6 mm 的通孔', 'y', 6),
    ('尺寸 85×47×4 mm', 'x', 47),
])
def test_supplementary_checks_do_not_reinterpret_other_quantities(text, dimension, value):
    from app.validation.requirement_binding import quoted_target_matches
    assert not quoted_target_matches(text, text, value, [
        dict(text=text, source_input_id='objective', source_kind='user')], dimension=dimension)


def test_plate_and_feature_checks_do_not_overlap():
    plan = design('单位 mm。总高15，厚 5 的底板，上表面有 4 个凸台，高 10。')
    checks = plan.design_brief.acceptance.checks
    assert [c.comparison.value for c in checks if c.kind == 'overall_dimension'] == [15]
    group, = (c.pattern for c in checks if c.pattern)
    assert (group.count, group.depth) == (4, 10)
    assert not any(c.pattern for c in design('成型一个圆柱，直径20 mm，高10 mm。').design_brief.acceptance.checks)
    plan = design('单实体底板上有一个圆形凸台，高 8 mm。')
    group, = (c.pattern for c in plan.design_brief.acceptance.checks if c.pattern)
    assert (group.count, group.depth) == (1, 8)
    assert design('外径 4 millimeters', targets=[
        dict(dimension='x', value=4, quote='外径 4 millimeters')]).design_brief.acceptance.checks[0].comparison.value == 4


def test_centers_and_count_follow_the_referenced_holes():
    checks = design('单位 mm。板 61×42×6，开 4 个直径 7 的通孔。').design_brief.acceptance.checks
    assert any(c.kind == 'hole_count' and c.comparison.value == 4 for c in checks)
    checks = design('板60×40×5mm，开一个直径8mm的通孔，居中。').design_brief.acceptance.checks
    assert any(c.kind == 'hole_position' for c in checks)
    checks = design('单实体板 100×60×10 mm，孔中心 (±20, ±10)，通孔直径 6 mm。').design_brief.acceptance.checks
    assert not any(c.kind == 'hole_position' for c in checks)
    assert any(c.kind == 'solid_count' and c.comparison.value == 1 for c in checks)
    bore, = (c.pattern for c in checks if c.pattern)
    assert set(bore.centers) == {(x, y) for x in (-20, 20) for y in (-10, 10)}


def test_pattern_sources_do_not_swap_pitch_diameter_and_different_cutters():
    text = '法兰外径 82 mm，厚10 mm，中心直径28 mm通孔，直径62 mm的分度圆均布六个直径5 mm通孔。'
    checks = design(text).design_brief.acceptance.checks
    inner, outer = (c.pattern for c in checks if c.pattern)
    assert (inner.diameter, inner.count, outer.pitch_diameter, outer.count, outer.diameter) == (28, 1, 62, 6, 5)
    assert not any(c.pattern for c in design('法兰边缘不做 R1 圆角。').design_brief.acceptance.checks)
    box = design('单位 mm。外形 90×65×30，矩形内腔 8×5 cm，深 2 cm。')
    cavity, = (c.pattern for c in box.design_brief.acceptance.checks if c.pattern)
    assert cavity.size == (80, 50) and cavity.depth == 20


def test_supplementary_feature_measurements_share_confirmed_units():
    sources = [dict(text='单位 cm。制作一个底板，长 6，宽 4，厚 1。', source_input_id='objective', source_kind='user'),
               dict(text='板上开 4 个直径 0.5 的盲孔，深 0.6。', source_input_id='answer-1', source_kind='confirmed')]
    objective = '\n'.join(s['text'] for s in sources)
    records, context = design_constraints(objective, sources)
    raw = compile_design({'description': '板'}, sources, records, context)
    plan = Planner._parse_plan_payload(raw)
    _validate_v2(plan.design_brief.acceptance, records)
    bore, = (c.pattern for c in plan.design_brief.acceptance.checks if c.pattern)
    assert (bore.diameter, bore.depth, bore.count, bore.through) == (5, 6, 4, False)


def test_checked_program_failures_use_the_actual_gate_even_with_ambiguous_text():
    for code, kind in [('geometry_validation_failed', 'GeometryError'), ('visual_validation_failed', 'VisualError')]:
        decision = decide_repair(category='validation', error_code=code, repair_count=0, seen_signatures=(),
                                 runtime_error_type=kind, error_message='Design objective: Fillet too large')
        assert decision.repairable


def test_diameter_edit_preserves_measured_group_and_requires_a_unique_verified_source():
    from app.validation.requirement_binding import measured_feature_change
    text = '仅将安装孔直径从 5 mm 改为 6 mm，其余不变。'
    sources = [dict(text=text, source_input_id='objective', source_kind='user', execution_scope='cad_geometry')]
    contract = design('单位 mm。以 (±22,±12) 为孔中心，各开直径 5 的通孔。中心有直径 12 的通孔。').design_brief.acceptance
    assert all(c.pattern for c in contract.checks)
    measurements = [dict(kind=c.kind, scope={}, check_id=c.check_id, values=[1],
                         pattern=c.pattern.model_dump(mode='json', exclude_none=True)) for c in contract.checks]
    state = {'revision_id':'base','verified_acceptance':{'revision_id':'base','measurements':measurements}}
    edited = measured_feature_change(text, sources, state)
    assert [c['pattern']['diameter'] for c in edited['checks']] == [6, 12]
    assert edited['checks'][0]['pattern']['centers'] == measurements[0]['pattern']['centers']
    assert measurements[0]['pattern']['diameter'] == 5
    assert measured_feature_change(text, sources, {**state, 'revision_id':'stale'}) is None
    measurements.append(measurements[0])
    assert measured_feature_change(text, sources, state) is None
