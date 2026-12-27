"""Durable acceptance must rederive connectivity, including negative results."""
from copy import deepcopy
from itertools import permutations
import math
from random import Random
from types import SimpleNamespace

import pytest

from app.contracts.acceptance import AcceptanceMeasurements, MeasurementEvidence
from app.contracts.acceptance_comparison import compare_feature_measurement
from app.contracts.acceptance_v2 import AcceptanceContractV2
from app.validation.durable_geometry import verify_geometry_evidence, verify_spatial_review
from app.contracts.hole_populations import digest, position_residuals
from app.contracts.measurement_binding import bind_measurement_scope
from tests.test_hole_populations import inventory


def void_report():
    contract = AcceptanceContractV2.model_validate(dict(objective='separate chambers', checks=[dict(
        check_id='air', binding_ref='r1', source_quote='separate chambers', description='separate',
        kind='void_connected', comparison=dict(op='eq', unit='count', value=0),
        scope=dict(region_min_mm=[0, 0, 0], region_max_mm=[3, 2, 2], centers_mm=[[.5, 1, 1], [2.5, 1, 1]]),
    )]))
    check = contract.checks[0].model_dump(mode='json')
    details = compare_feature_measurement(check, [0], 1e-7)
    details.pop('outcome')
    details.update(numerical_tolerance_mm=1e-7, region_mm=[[0, 0, 0], [3, 2, 2]], probe_components=[0, 1],
                   void_partition=dict(schema_version='void-partition.v1', solid_count=2,
                                        material_mm3=4, air_mm3=[4, 4], boundary_area_mm2=80,
                                        integration_error_mm3=0))
    row = MeasurementEvidence(check_id='air', outcome='passed', measured=[0],
                              method='connected_brep_void_components_in_explicit_region', details=details)
    return SimpleNamespace(request_sha256='a'*64, acceptance_contract=contract, outcome='passed',
                           artifacts=[SimpleNamespace(format='step', valid=True, solid_count=2)],
                           acceptance=AcceptanceMeasurements(contract_sha256=contract.digest(), evidence=(row,)))


@pytest.mark.parametrize('mutation', ['missing', 'merged', 'unbound', 'unknown', 'volume', 'solids', 'region',
                                      'uncertain', 'negative_error'])
def test_recheck_void_partition(mutation):
    report = void_report()
    def verify():
        verify_geometry_evidence(report, request_sha256='a'*64, acceptance=report.acceptance_contract,
                                 expected_solid_count=None)
    verify()
    details = report.acceptance.evidence[0].details
    if mutation == 'missing':
        del details['void_partition']
    elif mutation == 'merged':
        details['probe_components'] = [0, 0]
    elif mutation == 'unbound':
        details['probe_components'] = [0]
    elif mutation == 'unknown':
        details['probe_components'] = [0, 2]
    elif mutation == 'volume':
        details['void_partition']['material_mm3'] = 0
    elif mutation == 'solids':
        details['void_partition']['solid_count'] = 1
    elif mutation in ('uncertain', 'negative_error'):
        details['void_partition']['integration_error_mm3'] = 1 if mutation == 'uncertain' else -1
    else:
        details['region_mm'] = [[0, 0, 0], [2, 3, 2]]
    with pytest.raises(ValueError, match='void'):
        verify()


def assembly_report():
    contract = AcceptanceContractV2.model_validate(dict(objective='open shaft', checks=[dict(
        check_id='shaft', binding_ref='r1', source_quote='open shaft', description='shaft',
        kind='hole_through', comparison=dict(op='eq', unit='count', value=1),
        scope=dict(axis=[0, 0, 1], region_min_mm=[-2, -2, -1], region_max_mm=[2, 2, 9]),
    )]))
    member = inventory([4])['coverage']
    bore = member['passages'][0]
    bore.update(origin=[0, 0, 0], axis=[0, 0, 1], start=0, end=8)
    proof = dict(axis=bore['axis'], origin_mm=bore['origin'], shaft_diameter_mm=4,
                 passage_interval_mm=[0, 8], blocking_solids=0, blocking_material_mm3=0,
                 blocked_end_area_mm2=[0, 0], exterior_end_area_mm2=[math.pi * (bore['diameter']/2)**2]*2,
                 end_sections_connected_to_exterior=[True, True])
    data = dict(schema_version='hole-inventory.v3', complete=True, selected_indices=[[0, 0]],
                members=[dict(solid_index=0, coverage=member)],
                member_bounds_mm=[[-5, -5, 0, 5, 5, 8], [10, 10, 0, 20, 20, 8]],
                passages=[dict(bore, through_evidence=proof)])
    details = compare_feature_measurement(contract.checks[0].model_dump(mode='json'), [1], 1e-7, feature_count=1)
    details.pop('outcome')
    details.update(numerical_tolerance_mm=1e-7, hole_inventory=data, hole_inventory_sha256=digest(data))
    row = MeasurementEvidence(check_id='shaft', outcome='passed', measured=[1],
                              method='complete_shaft_and_exterior_connected_end_sections', details=details)
    return SimpleNamespace(request_sha256='a'*64, acceptance_contract=contract, outcome='passed',
                           artifacts=[SimpleNamespace(format='step', valid=True, solid_count=2)],
                           acceptance=AcceptanceMeasurements(contract_sha256=contract.digest(), evidence=(row,)))


@pytest.mark.parametrize('mutation', ['stale', 'dropped', 'moved', 'missing_member', 'wrong_owner',
                                      'out_of_scope', 'blocked', 'partial_disk', 'precision'])
def test_members_and_obstruction_rechecked_even_with_new_digest(mutation):
    report = assembly_report()
    def verify():
        verify_geometry_evidence(report, request_sha256='a'*64, acceptance=report.acceptance_contract,
                                 expected_solid_count=None)
    verify()
    details = report.acceptance.evidence[0].details
    data = deepcopy(details['hole_inventory'])
    if mutation == 'stale':
        data = inventory([4])
    elif mutation == 'dropped':
        report.artifacts[0].solid_count = 3
    elif mutation == 'moved':
        data['member_bounds_mm'][1] = [-3, -3, 8, 3, 3, 12]
    elif mutation == 'missing_member':
        data['members'] = []
    elif mutation == 'wrong_owner':
        data['selected_indices'] = [[1, 0]]
    elif mutation == 'out_of_scope':
        data['members'][0]['coverage']['passages'][0]['origin'] = [4, 4, 0]
    elif mutation == 'blocked':
        data['passages'][0]['through_evidence']['blocked_end_area_mm2'][1] = 1
    elif mutation == 'partial_disk':
        data['passages'][0]['through_evidence']['exterior_end_area_mm2'][0] = 8
    else:
        details['numerical_tolerance_mm'] = 1
    details.update(hole_inventory=data, hole_inventory_sha256=digest(data))
    with pytest.raises(ValueError):
        verify()


@pytest.mark.parametrize('fixture', [assembly_report, void_report])
@pytest.mark.parametrize('change', ['artifact', 'revision', 'manifest', 'scope', 'measurement', 'count', 'omission'])
def test_recheck_before_sealing_a_staged_assembly(fixture, change):
    source = fixture()
    contract = source.acceptance_contract
    step_hash = 'b'*64
    context = dict(schema_version='measurement-context.v1', base_revision_id='base',
                   checkpoint_manifest_id='stage', artifact_sha256s=[step_hash])
    report = dict(acceptance=source.acceptance.model_dump(mode='json'), outcome='passed',
                  artifacts=[dict(format='step', solid_count=2, sha256=step_hash)])
    row = report['acceptance']['evidence'][0]
    check = contract.checks[0].model_dump(mode='json')
    row['details']['measurement_binding'] = bind_measurement_scope(
        check, acceptance_digest=contract.digest(), context=context, artifact_sha256=step_hash,
        resolved_scope=check['scope'], frame_origin=None, evidence=row)
    params = dict(revision_id='base', manifest_id='stage', step_hashes=[step_hash])
    verify_spatial_review(report, contract, **params)
    if change == 'artifact':
        report['artifacts'][0]['sha256'] = 'c'*64
        params['step_hashes'] = ['c'*64]
    elif change in ('revision', 'manifest'):
        params[change + '_id'] = 'different'
    elif change == 'scope':
        binding = row['details']['measurement_binding']
        binding['resolved_scope']['region_min_mm'][0] -= 1
        binding['binding_digest'] = digest({k: v for k, v in binding.items() if k != 'binding_digest'})
    elif change == 'measurement':
        row['measured'][0] = 1 - row['measured'][0]
    elif change == 'count':
        report['artifacts'][0]['solid_count'] = 1
    else:
        report['acceptance']['evidence'] = []
    with pytest.raises(ValueError):
        verify_spatial_review(report, contract, **params)


@pytest.mark.parametrize('change', ['residual', 'precision', 'enumeration'])
def test_position_residuals_are_recomputed_from_frozen_centers(change):
    report = assembly_report()
    frozen = report.acceptance_contract.model_dump(mode='json')
    check = frozen['checks'][0]
    check.update(kind='hole_position', comparison=dict(op='eq', unit='mm', value=0))
    check['scope']['centers_mm'] = [[0, 0, 3]]
    contract = AcceptanceContractV2.model_validate(frozen)
    check = contract.checks[0].model_dump(mode='json')
    details = deepcopy(report.acceptance.evidence[0].details)
    details.update(compare_feature_measurement(check, [0], 1e-7, feature_count=1))
    details.pop('outcome')
    def verify():
        row = MeasurementEvidence(check_id='shaft', outcome='passed', measured=[0],
                                  method='hole_axes_transverse_locations', details=details)
        report.acceptance_contract = contract
        report.acceptance = AcceptanceMeasurements(contract_sha256=contract.digest(), evidence=(row,))
        verify_geometry_evidence(report, request_sha256='a'*64, acceptance=contract, expected_solid_count=None)
    verify()
    data = details['hole_inventory']
    if change == 'residual':
        for bore in (data['members'][0]['coverage']['passages'][0], data['passages'][0]):
            bore['origin'] = [1, 0, 0]
        data['passages'][0]['through_evidence']['origin_mm'] = [1, 0, 0]
    elif change == 'precision':
        details['numerical_tolerance'] = 1
    else:
        data['selected_indices'][0][0] = False
    details['hole_inventory_sha256'] = digest(data)
    with pytest.raises(ValueError):
        verify()


def test_matching_minimizes_worst_error_against_exhaustive_assignments():
    random = Random(42)
    for n in range(1, 7):
        for _ in range(12):
            points = [(random.randrange(16), random.randrange(16)) for _ in range(2*n)]
            targets, origins = points[:n], points[n:]
            scope = dict(axis=[0, -2, 0], centers_mm=[[x, 8, z] for x, z in targets])
            holes = [dict(origin=[x, 0, z]) for x, z in origins]
            expected = min(max(map(math.dist, targets, order)) for order in permutations(origins))
            measured = position_residuals(scope, holes)
            assert len(measured) == n and max(measured) == expected
            assert measured == position_residuals(scope, holes[::-1])
            assert position_residuals(scope, holes[1:]) == []
