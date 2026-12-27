"""Vision may consume measurements only for the exact candidate and requirement."""
import pytest
import trimesh
from app.contracts.acceptance import AcceptanceContract
from app.validation.durable_visual import brief_with_verified_geometry
from sandbox.geometry_validation import validate_geometry_files


def evidence(tmp_path):
    path=tmp_path/'box.stl';trimesh.creation.box(extents=[4,6,8]).export(path)
    report=validate_geometry_files([{'role':'model','format':'stl','path':str(path)}],expected_solid_count=1)
    contract=AcceptanceContract.model_validate({'objective':'one connected part','checks':[{
        'check_id':'connected','kind':'solid_count','nominal':1,'description':'connected','source_quote':'one connected part'}]})
    report['acceptance']={'contract_sha256':contract.digest(),'evidence':[{
        'check_id':'connected','outcome':'passed','method':'mesh_components',
        'measured':[report['artifacts'][0]['solid_count']]}]}
    return {'acceptance':contract.model_dump(mode='json')},{'id':'evidence-1','staging_manifest_id':'candidate-1','evidence':report}


def test_vision_receives_same_artifact_measured_facts(tmp_path):
    brief,record=evidence(tmp_path)
    prepared=brief_with_verified_geometry(brief,record,'candidate-1')
    assert prepared['verified_geometry']['evidence'][0]['measured']==[1]
    assert 'verified_geometry' not in brief


def test_cross_candidate_and_cross_contract_facts_rejected(tmp_path):
    brief,record=evidence(tmp_path)
    with pytest.raises(ValueError,match='another candidate'):
        brief_with_verified_geometry(brief,record,'candidate-2')
    brief['acceptance']['checks'][0]['nominal']=2
    with pytest.raises(ValueError,match='another requirement'):
        brief_with_verified_geometry(brief,record,'candidate-1')


def test_user_supplied_measurements_are_not_authoritative():
    assert brief_with_verified_geometry({'verified_geometry':{'all_checks':'passed'}},None,'candidate-1')=={}


@pytest.fixture
def manual_candidate():
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.contracts.measurement_binding import bind_measurement_scope
    from app.contracts.acceptance_comparison import compare_feature_measurement
    from app.validation.gate_policy import geometry_preview_allowed

    contract = AcceptanceContractV2.model_validate(dict(objective='one part, verify load', checks=[
        dict(check_id='body', kind='solid_count', binding_ref='body', description='one part',
             source_quote='one part', comparison=dict(op='eq', value=1, unit='count'))],
        verification_limits=['verify load'], manual_review_only=True))
    frozen = contract.model_dump(mode='json')
    brief = dict(acceptance=frozen, design_state={'active': [{'id': 'body'}], 'base_revision_id': 'source',
                                                 'obligations': {'body': {'evidence': 'measured'}}})
    artifact = dict(role='model', format='step', filename='part.step', sha256='a'*64, size_bytes=1024,
                    parseable=True, valid=True, solid_count=1,
                    bounds_mm=dict(x_min=0, x_max=4, y_min=0, y_max=6, z_min=0, z_max=8))
    report = dict(schema_version='durable-geometry-report.v1', artifact_kind='solid', dimension_tolerance=0,
                  request_sha256='b'*64, artifacts=[artifact], outcome='indeterminate',
                  acceptance_contract=frozen, issues=['acceptance:verification_unavailable'])
    record = dict(id='evidence-1', staging_manifest_id='candidate-1', evidence=report)
    context = dict(schema_version='measurement-context.v1', base_revision_id='source',
                   checkpoint_manifest_id='candidate-1', artifact_sha256s=[artifact['sha256']])
    check = frozen['checks'][0]
    row = dict(check_id='body', outcome='passed', method='brep_solid_count', measured=[1], issues=[])
    details = compare_feature_measurement(check, [1], 1e-7)
    details.pop('outcome')
    row['details'] = details
    details['measurement_binding'] = bind_measurement_scope(
        check, acceptance_digest=contract.digest(), context=context, artifact_sha256=artifact['sha256'],
        resolved_scope=check['scope'], frame_origin=None, evidence=row)
    report['acceptance'] = dict(contract_sha256=contract.digest(), evidence=[row])
    assert geometry_preview_allowed(report)
    return brief, record


def test_manual_review_shares_only_complete_measurements_and_keeps_limits(manual_candidate):
    brief, record = manual_candidate
    report = record['evidence']
    row = report['acceptance']['evidence'][0]
    prepared = brief_with_verified_geometry(brief, record, 'candidate-1')
    assert prepared['verified_geometry']['evidence'][0]['measured'] == [1]
    assert prepared['manual_review_limits'] == ['verify load']
    assert report['outcome'] == 'indeterminate'
    row.update(outcome='indeterminate', measured=[])
    assert 'verified_geometry' not in brief_with_verified_geometry(brief, record, 'candidate-1')
    row.update(outcome='failed', measured=[2])
    assert 'verified_geometry' not in brief_with_verified_geometry(brief, record, 'candidate-1')


@pytest.mark.parametrize('key', ['artifact_sha256', 'base_revision_id', 'checkpoint_manifest_id', 'check_id'])
def test_manual_review_rejects_facts_from_another_candidate(manual_candidate, key):
    from app.contracts.measurement_binding import binding_digest
    brief, record = manual_candidate
    proof = record['evidence']['acceptance']['evidence'][0]['details']['measurement_binding']
    proof[key] = 'c'*64
    proof['binding_digest'] = binding_digest({k: v for k, v in proof.items() if k != 'binding_digest'})
    with pytest.raises(ValueError):
        brief_with_verified_geometry(brief, record, 'candidate-1')


@pytest.mark.asyncio
@pytest.mark.parametrize('match, coverage', [(True, 'passed'), (False, 'failed'), (None, 'indeterminate')])
async def test_visual_judgment_cannot_clear_manual_limits(tmp_path, manual_candidate, match, coverage):
    from unittest.mock import AsyncMock
    from app.validation.durable_visual import DurableVisualValidator, ReviewEvidenceError, VisualJudgment

    brief, record = manual_candidate
    validator = DurableVisualValidator(provenance_reader=lambda: {'provider': 'test'})
    verdict = VisualJudgment(is_match=match, confidence=.95, coverage={'body': coverage},
                             issues=['test finding'] if not match else [])
    validator._read_judgment = AsyncMock(return_value=(verdict, 'test'))
    paths = tuple(tmp_path / f'{i}.png' for i in range(4))
    for path in paths:
        path.touch()
    prepared = brief_with_verified_geometry(brief, record, 'candidate-1')
    result = validator.judge(objective='test', design_brief=prepared, render_paths=paths)
    if match:
        with pytest.raises(ReviewEvidenceError, match='unverified_requirement'):
            await result
    else:
        assert (await result)[0] == verdict
    validator._read_judgment.assert_awaited_once()
