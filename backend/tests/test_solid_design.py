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


def test_negative_requirements_and_dimension_ownership():
    for phrase in ('中心开一个盲孔，直径5，深4，不要通孔', '禁止开通孔，中心一个Ø5盲孔，深4'):
        checks = design(f'单位 mm。板80×46×10，{phrase}。').design_brief.acceptance.checks
        assert not any(c.kind == 'hole_through' for c in checks)
        bore, = (c.pattern for c in checks if c.pattern and c.pattern.count)
        assert (bore.count, bore.diameter, bore.depth, bore.centered, bore.through) == (1, 5, 4, True, False)
    for coords in ('(5,0)', '（5，0）'):
        checks = design(f'单位 mm。圆盘直径70，厚12，不要在{coords}开通孔。').design_brief.acceptance.checks
        bore, = (c.pattern for c in checks if c.pattern and c.pattern.feature == 'bore')
        assert bore.count == 0 and bore.centers == ((5, 0),) and bore.diameter is None
    for size in ('Ø9', '直径 9 '):
        checks = design(f'单位 mm。板81×43×8，开2个{size}盲孔，深4。').design_brief.acceptance.checks
        group, = (c.pattern for c in checks if c.pattern)
        assert (group.count, group.diameter, group.depth) == (2, 9, 4)


def test_exclusion_at_a_location_distinguishes_other_hole_types_from_missing_evidence():
    from app.contracts.feature_patterns import pattern_matches
    checks = design('单位 mm。板60×40×10，中心不要开通孔。').design_brief.acceptance.checks
    excluded, = (c.pattern.model_dump() for c in checks if c.pattern)
    row = dict(center=[0,0], origin=[0,0], axis=[0,0,1], diameter=5)
    for through, expected in ((True, False), (False, True), (None, None)):
        assert pattern_matches(excluded, [dict(row, through=through)], 1e-6) is expected


def test_repeated_features_keep_parent_positions_and_scope():
    from app.contracts.feature_patterns import pattern_matches
    checks = design('单位 mm。一个64×52×4的底板，四角各有一个高9的凸台。'
                    '每个凸台顶面中心开一个直径4的盲孔，深3。').design_brief.acceptance.checks
    raised, bore = (c.pattern for c in checks if c.pattern)
    assert raised.count == bore.count == 4 and bore.on_projection
    assert [c.comparison.value for c in checks if c.kind == 'overall_dimension'] == [64, 52]
    rows = [dict(center=[x,y],origin=[0,0],axis=[0,0,1],diameter=4,depth=3,through=False,
                 entrance='+z',on_projection=True) for x in (-20,20) for y in (-15,15)]
    assert pattern_matches(bore.model_dump(), rows, 1e-6)
    rows[-1]['on_projection'] = False
    assert not pattern_matches(bore.model_dump(), rows, 1e-6)


def test_coordinate_edits_partition_and_recheck_the_sealed_array():
    from app.validation.requirement_binding import measured_feature_change
    from app.contracts.acceptance_v2 import decode_acceptance
    from app.contracts.feature_patterns import pattern_matches
    points = [[-17,0], [0,17], [17,0], [0,-17]]
    original = dict(feature='bore', diameter=4, pitch_diameter=34, through=True, count=4,
                    equally_spaced=True, centers=points)
    rows = [dict(check_id='ring', kind='feature_pattern', pattern=original, values=[1], scope={})]
    state = dict(revision_id='a', verified_acceptance=dict(revision_id='a', measurements=rows))
    def bind(text):
        sources = [dict(source_input_id='objective', text=text, source_kind='user', execution_scope='cad_geometry')]
        return measured_feature_change(text, sources, state)
    for text, selected in [
        ('仅把（-17，0）的孔径从4 mm改为5 mm，其余不变。', [0]),
        ('将孔径从4 mm改为5 mm，仅针对(-17,0)。', [0]),
        ('只把(-17,0)的孔径由4 mm改为5 mm并保持其他孔不变。', [0]),
        ('只改安装孔直径从4 mm改为5 mm，（-17，0）的孔不要动。', [1,2,3]),
        ('除(-17,0)外，其他孔径从4 mm改为5 mm，其余不变。', [1,2,3]),
        ('仅将四个孔径从4 mm改为5 mm，其余不变。', [0,1,2,3]),
    ]:
        checks = decode_acceptance(bind(text)).checks
        facts = [dict(center=p,axis=[0,0,1],through=True,depth=9,diameter=5 if i in selected else 4)
                 for i,p in enumerate(points)]
        assert all(pattern_matches(c.pattern.model_dump(),facts,1e-6) for c in checks)
        facts[0]['diameter'] += .2
        assert not all(pattern_matches(c.pattern.model_dump(),facts,1e-6) for c in checks)
    assert bind('仅将其中一个孔径从4 mm改为5 mm，其余不变。') is None
    assert bind('仅将(31,0)的孔径从4 mm改为5 mm，其余不变。') is None
    for subject in ('这个孔', '选中的孔', '该孔', '某个安装孔'):
        assert bind(f'仅把{subject}的直径从4 mm改为5 mm，其余不变。') is None
    assert original['diameter'] == 4 and original['equally_spaced']


def test_radial_measurement_distinguishes_unobservable_reversed_and_uneven_arrays():
    from app.contracts.feature_patterns import pattern_matches
    plan = design('单位 mm。背板直径74，厚6。叶片从+Y方向起，俯视逆时针弯曲34°。均布4片叶片，高11。')
    checks = plan.design_brief.acceptance.checks
    blade, = (c.pattern for c in checks if c.pattern and c.pattern.feature == 'projection')
    assert blade.depth == 11 and blade.start_degrees == 90 and blade.sweep_degrees == 34
    assert not any(c.kind == 'overall_dimension' and c.comparison.value == 6 for c in checks)
    ends = [dict(root_radius=14, tip_radius=31, start_degrees=i*90, sweep_degrees=34) for i in range(4)]
    row = dict(count=4, depth=11, centers=[[0,0]]*4, sizes=[[7,6]]*4, radial=ends)
    assert pattern_matches(blade.model_dump(), [row], 1e-6)
    ends[0]['start_degrees'] += 1
    assert pattern_matches(blade.model_dump(), [row], 1e-6) is False
    ends[0].update(start_degrees=0,sweep_degrees=-34)
    assert pattern_matches(blade.model_dump(), [row], 1e-6) is False
    ends[0] = None
    assert pattern_matches(blade.model_dump(), [row], 1e-6) is None


def test_manual_review_preserves_frozen_measurements():
    text = '总长 71 mm，握持区贴合手部自由曲面。'
    contract = design(text, review_quotes=['握持区贴合手部自由曲面','没有来源']).design_brief.acceptance
    assert contract.verification_limits == ('握持区贴合手部自由曲面',)
    assert any(c.kind == 'overall_dimension' and c.comparison.value == 71 for c in contract.checks)
    from app.contracts.acceptance import MeasurementEvidence, acceptance_outcome
    for outcome, expected in [('failed', 'failed'), ('indeterminate', 'indeterminate'), ('passed', 'indeterminate')]:
        rows = tuple(MeasurementEvidence(check_id=c.check_id, method='final_step_brep', outcome=outcome)
                     for c in contract.checks)
        assert acceptance_outcome(contract, rows) == expected
    with pytest.raises(ValidationError, match='manual review'):
        type(contract).model_validate({**contract.model_dump(), 'verification_limits': ['missing capability']})


def test_commas_and_coordinate_lists_preserve_feature_ownership():
    checks = design('单位 mm。矩形板 77×53×12。底面中心开一个直径 7，深 5 的盲孔，不要通孔。').design_brief.acceptance.checks
    blind, = (c.pattern for c in checks if c.pattern and c.pattern.through is False)
    assert (blind.count, blind.centered, blind.entrance, blind.depth, blind.diameter) == (1, True, '-z', 5, 7)
    checks = design('单位 mm。矩形板 77×53×12。四角各开一个直径 3 的通孔，孔中心是 (±26, ±16)。').design_brief.acceptance.checks
    assert not any(c.kind == 'hole_position' for c in checks)
    assert any(c.pattern and len(c.pattern.centers) == 4 for c in checks)


@pytest.mark.parametrize('description', [
    '沿 X 方向均匀排列 3 条平行筋，沿 Y 贯穿，最外侧中心线在 X=-18 与 X=18。',
    '均布 3 条平行筋。每条筋沿 Y 贯穿整个宽度。最外侧筋中心线在 X=-18 与 X=18。',
])
def test_array_direction_and_span_are_independent(description):
    checks = design('单位 mm。底板 56×38×6。' + description).design_brief.acceptance.checks
    group, = (c.pattern for c in checks if c.pattern)
    assert group.layout == 'x' and group.limits == (-18, 18) and group.full_span and group.equally_spaced


def test_local_edits_retain_measured_centers_and_recompute_material_on_repeated_splits():
    import math
    from app.contracts.acceptance_v2 import decode_acceptance
    from app.contracts.feature_patterns import pattern_matches
    from app.services.revision_validation import _measured_pattern
    from app.validation.requirement_binding import measured_feature_change
    check, = (c for c in design('单位 mm。四角各开一个直径 4 的通孔。').design_brief.acceptance.checks if c.pattern)
    facts = [dict(center=[x,y], origin=[0,0], axis=[0,0,1], through=True, depth=8, diameter=4)
             for x in (-13,13) for y in (-9,9)]
    group = _measured_pattern(check, dict(observations=facts, numerical_tolerance_mm=1e-7))
    assert group['centers'] == [r['center'] for r in facts]
    rows = [dict(check_id=check.check_id, kind=check.kind, pattern=group, values=[1], scope={})]
    volume = 10000
    for xy, old, selected in [('±13,9', 4, [1,3]), ('13,9', 5, [3])]:
        text = f'仅将({xy})的孔径从{old} mm改为{old+1} mm，其余不变。'
        sources = [dict(source_input_id='objective', text=text, source_kind='user', execution_scope='cad_geometry')]
        state = dict(revision_id='a', verified_acceptance=dict(revision_id='a', measurements=rows, volume_mm3=volume))
        checks = decode_acceptance(measured_feature_change(text, sources, state)).checks
        for i in selected:
            facts[i]['diameter'] += 1
        volume -= len(selected)*math.pi*2*((old+1)**2-old**2)
        value, = (c.comparison.value for c in checks if c.kind == 'volume')
        assert value == pytest.approx(volume)
        assert all(pattern_matches(c.pattern.model_dump(),facts,1e-7) for c in checks if c.pattern)
        rows = [dict(check_id=c.check_id,kind=c.kind,scope={},pattern=c.pattern.model_dump() if c.pattern else None,
                     values=[c.comparison.value]) for c in checks]
