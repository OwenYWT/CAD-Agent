"""A saved bounding rectangle alone never authorizes a pocket delivery."""
from copy import deepcopy

import pytest

from app.contracts.acceptance_v2 import AcceptanceContractV2, FeaturePattern
from app.contracts.measurement_binding import bind_measurement_scope
from app.validation.durable_geometry import verify_pocket_evidence


def test_pocket_requires_a_defined_local_frame_and_active_filters():
    pattern = FeaturePattern(feature='pocket', size=(20, 12), depth=6)
    assert not {'island_count', 'pocket_frame'} & pattern.model_dump().keys()
    frame = dict(normal=[0, -1, 0], x_axis=[1, 0, 0])
    pocket = FeaturePattern(feature='pocket', size=(20, 12), island_count=1, pocket_frame=frame)
    pocket.validate_probe_fields()
    for normal in ([0, 0, 0], [0, 0, 2], [1, 0, 0]):
        with pytest.raises(ValueError, match='perpendicular unit'):
            FeaturePattern(feature='pocket', size=(20, 12), pocket_frame=dict(frame, normal=normal))
    with pytest.raises(ValueError, match='Unsupported'):
        FeaturePattern(feature='bore', count=1, island_count=1).validate_probe_fields()
    with pytest.raises(ValueError, match='positive'):
        FeaturePattern(feature='pocket', size=(2, 1), depth=0).validate_probe_fields()
    for size in ((0, 1), (2, 0)):
        with pytest.raises(ValueError, match='positive'):
            FeaturePattern(feature='pocket', size=size).validate_probe_fields()


def test_opening_proof_required_even_with_a_positive_review_and_matching_step():
    contract = AcceptanceContractV2.model_validate(dict(objective='open pocket', checks=[
        dict(check_id='cut', binding_ref='t1', description='rectangular slot', source_quote='open pocket',
             kind='feature_pattern', pattern=dict(feature='pocket', size=[20, 12], depth=6, centered=True),
             comparison=dict(op='eq', value=1, unit='count'))]))
    check = contract.checks[0].model_dump(mode='json')
    artifact = 'a' * 64
    context = dict(schema_version='measurement-context.v1', base_revision_id='source',
                   checkpoint_manifest_id='new', artifact_sha256s=[artifact])

    def seal(facts, file=artifact):
        row = dict(check_id='cut', method='analytic_surface_inventory', outcome='passed', measured=[1],
                   details=dict(numerical_tolerance_mm=1e-7, observations=facts))
        row['details']['measurement_binding'] = bind_measurement_scope(
            check, acceptance_digest=contract.digest(), context=context, artifact_sha256=artifact,
            resolved_scope=check['scope'], frame_origin=None, evidence=row)
        report = dict(acceptance=dict(contract_sha256=contract.digest(), evidence=[row]))
        verify_pocket_evidence(report, contract, revision_id='source', manifest_id='new', step_hashes=[file])

    good = dict(floor=[-10, -6, 1, 10, 6, 1], mouth=[-10, -6, 7, 10, 6, 7],
                residual_mm3=0, island_heights=[])
    inventory = [dict(method='rectangular_pockets.v1', frame=None, origin=[0, 0], pockets=[good])]
    seal(inventory)
    with pytest.raises(ValueError, match='different artifact'):
        seal(inventory, file='b'*64)
    for old in ([], [dict(size=[20, 12], depth=6, center=[0, 0], origin=[0, 0])]):
        with pytest.raises(ValueError, match='measured STEP surfaces'):
            seal(old)
    for bad in (dict(residual_mm3=3), dict(island_heights=[2]), dict(mouth=[-11, -6, 7, 11, 6, 7]),
                dict(floor=[-10, -6, 2, 10, 6, 2])):
        changed = deepcopy(inventory)
        changed[0]['pockets'][0].update(bad)
        with pytest.raises(ValueError, match='measured STEP surfaces'):
            seal(changed)
