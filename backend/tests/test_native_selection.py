"""Selection contract/decision tests; real kernel transport is tested in E2E."""
from copy import deepcopy
from uuid import UUID, uuid4

import pytest

from app.api.documents import OperationRequest
from app.freecad.contracts import FreeCADOperationPlan
from app.freecad.selection import SelectionContextV1, SelectionError, freeze_selection, validate_selected_operations
from app.freecad.semantic_state import project_semantic_state, bounded_agent_context
from app.workflows.temporal import OperationContextV1


@pytest.mark.parametrize("action,dimension", [("fillet", "radius_mm"), ("chamfer", "size_mm")])
def test_dressup_requires_current_measured_tip_and_tracks_subsequent_writes(action, dimension):
    from types import SimpleNamespace

    structure = {"status": "measured", "members": ["Blank", "Bored"], "body_tip": "Bored"}
    state = {"objects": [{"name": "Stock", "type_id": "PartDesign::Body", "structure": structure},
                         {"name": "Blank", "type_id": "PartDesign::Pad"},
                         {"name": "Bored", "type_id": "PartDesign::Pocket"}],
             "selection_context": {"features": [{"kernel_name": "Blank"}]}}

    def validate(*targets):
        plan = SimpleNamespace(operations=[
            SimpleNamespace(action="feature." + action, op_id=f"edit{i}",
                            args={"target": target, "name": f"Trim{i}", dimension: .2})
            for i, target in enumerate(targets)])
        return validate_selected_operations(plan, state)

    with pytest.raises(SelectionError, match="末端"):
        validate("Blank")
    state["selection_context"]["features"][0]["kernel_name"] = "Bored"
    validate("Bored", "Trim0")
    with pytest.raises(SelectionError, match="末端"):
        validate("Bored", "Bored")
    structure["body_tip"] = None
    with pytest.raises(SelectionError, match="末端"):
        validate("Bored")
    state["selection_context"]["features"][0]["kernel_name"] = "Stock"
    structure["body_tip"] = "Bored"
    validate("Stock")
    with pytest.raises(SelectionError, match="末端"):
        validate("Blank")


def example():
    document, revision = uuid4(), uuid4()
    state = {"objects": [{"name": "Sketch", "out": [], "type_id": "Sketcher::SketchObject", "sketch": {"geometry_count": 2}},
        {"name": "Hole", "type_id": "PartDesign::Hole", "out": ["Sketch"]},
        {"name": "Pad", "type_id": "PartDesign::Pad", "out": []}], "parameters": []}
    projection = project_semantic_state(document, state, revision_id=revision)
    projection.update(revision_id=str(revision), fcstd={"artifact_id": str(uuid4())}, parameter_state_sha256="a"*64)
    selection = SelectionContextV1(revision_id=revision, state_version=2,
        feature_ids=[UUID(projection["features"][1]["id"])])
    return state, projection, selection


def test_versioned_selection_rejects_foreign_stale_and_leaves_text_to_review():
    _, projection, selection = example()
    args = {"revision_id": selection.revision_id, "state_version": 2, "objective": "修改整个孔特征的直径"}
    frozen = freeze_selection(projection, selection, **args)
    assert frozen["features"][0]["kernel_name"] == "Hole"
    for changed in ({"state_version": 4}, {"revision_id": uuid4()}, {"feature_ids": (uuid4(),)}):
        with pytest.raises(SelectionError):
            freeze_selection(projection, selection.model_copy(update=changed), **args)
    for objective in ("把这个孔改成 8mm", "不要把这条边倒圆角，保留孔"):
        assert freeze_selection(projection, selection, **{**args, "objective": objective}) == frozen


def test_frozen_context_is_in_bounded_provider_input_and_blocks_wrong_feature():
    state, projection, selection = example()
    state["selection_context"] = freeze_selection(projection, selection, revision_id=selection.revision_id,
        state_version=2, objective="修改整个孔特征")
    context = bounded_agent_context(state)
    assert [f["name"] for f in context["features"]] == ["Hole", "Sketch"]
    assert context["selection_context"]["state_version"] == 2
    def plan(name):
        return FreeCADOperationPlan.model_validate({"schema_version": "freecad-operation-plan.v1",
            "document_name": "Model", "operations": [{"op_id": "edit", "action": "property.set",
            "args": {"object": name, "property": "Length", "value": 8}}, {"op_id": "export",
            "action": "document.export", "args": {"formats": ["fcstd", "step", "stl"], "basename": "model"}}]})
    validate_selected_operations(plan("Hole"), state)
    with pytest.raises(SelectionError, match="范围之外"):
        validate_selected_operations(plan("Pad"), state)


def test_selector_requires_exact_measured_binding_not_symmetric_or_incomplete_hint():
    _, projection, selection = example()
    selector = {"revision_id": str(selection.revision_id), "object_name": "Hole", "subelement_kind": "edge",
        "geometry": "circular", "axis": "z", "extreme": "max", "radius_mm": 3,
        "center": {"x": 10, "y": 10, "z": 6}}
    selected = SelectionContextV1.model_validate({**selection.model_dump(), "topology_selector": selector})
    args = {"revision_id": selection.revision_id, "state_version": 2, "objective": "把这条边倒圆角"}
    with pytest.raises(SelectionError, match="唯一"):
        freeze_selection(projection, selected, **args)
    measured = deepcopy(projection)
    measured["features"][1]["topology_bindings"] = [selector]
    assert freeze_selection(measured, selected, **args)["topology_selector"]["radius_mm"] == 3


def test_absent_selection_preserves_old_rest_and_operation_context_serialization():
    revision = uuid4()
    body = {"action": "modify", "expected_base_revision_id": str(revision), "expected_state_version": 0,
        "idempotency_key": "old-client", "lease_token": None, "allow_rebase": False,
        "objective": "change diameter", "modification": None}
    assert OperationRequest.model_validate(body).model_dump(mode="json") == body
    old = {"schema_version": "mcad-operation-context.v1", "rule": "explicit_rest_operation", "source_channel": "rest",
        "panel_id": None, "requested_operation": "modify", "resolved_operation": "modify",
        "requested_modeling_backend": "auto", "submission_modeling_backend": "freecad", "base_revision_id": str(revision),
        "base_source_kind": "fcstd_artifact", "base_source_id": str(uuid4()), "base_source_sha256": "a"*64}
    assert OperationContextV1.model_validate(old).model_dump(mode="json") == old


def test_selected_hole_dependencies_are_readable_but_do_not_authorize_upstream_writes():
    state, projection, selection = example()
    # Real FreeCAD Hole.OutList includes its support Pad; the profile sketch
    # also references that Pad for attachment. Neither reference grants edits.
    state['objects'][1]['out'] = ['Sketch','Pad']
    state['objects'][0]['out'] = ['Pad']
    state['selection_context'] = freeze_selection(projection, selection,
        revision_id=selection.revision_id,state_version=2,objective='修改整个孔特征')
    def plan(action,args):
        return FreeCADOperationPlan.model_validate({'document_name':'Model','operations':[
            {'op_id':'edit','action':action,'args':args},
            {'op_id':'export','action':'document.export','args':{'formats':['fcstd','step'],'basename':'model'}}]})
    validate_selected_operations(plan('sketch.set_constraint',{'sketch':'Sketch','constraint_index':0,
        'expected_type':'Radius','value_mm':4}),state)
    for action,args in [('property.set',{'object':'Pad','property':'Length','value':20}),
                        ('property.set',{'object':'Unknown','property':'Length','value':20}),
                        ('sketch.create',{'name':'SurpriseSketch','body':'OtherBody'}),
                        ('assembly.instance',{'object':'SurpriseLink','source':'Pad','translation_mm':[0,0,0]})]:
        with pytest.raises(SelectionError):
            validate_selected_operations(plan(action,args),state)


def test_unique_edge_does_not_authorize_resizing_an_entire_multi_hole_feature():
    state, projection, selection = example()
    selector = {'revision_id':str(selection.revision_id),'object_name':'Hole','subelement_kind':'edge',
        'geometry':'circular','axis':'z','extreme':'max','radius_mm':3,'center':{'x':10,'y':10,'z':6}}
    projection['features'][1]['topology_bindings']=[selector]
    selected=SelectionContextV1.model_validate({**selection.model_dump(),'topology_selector':selector})
    state['selection_context']=freeze_selection(projection,selected,revision_id=selection.revision_id,
        state_version=2,objective='将这个孔的边缘倒圆角')
    plan=FreeCADOperationPlan.model_validate({'document_name':'Model','operations':[
        {'op_id':'wrong-whole-feature','action':'property.set','args':{'object':'Hole','property':'Diameter','value':8}},
        {'op_id':'export','action':'document.export','args':{'formats':['fcstd','step'],'basename':'model'}}]})
    with pytest.raises(SelectionError,match='子元素'):
        validate_selected_operations(plan,state)


def test_measured_face_does_not_grant_an_unexecutable_write_scope():
    _, projection, selection = example()
    selector = dict(revision_id=str(selection.revision_id), object_name='Hole', subelement_kind='face',
                    geometry='planar', axis='x', extreme='max')
    projection['features'][1]['topology_bindings'] = [selector]
    selected = SelectionContextV1.model_validate({**selection.model_dump(), 'topology_selector': selector})
    with pytest.raises(SelectionError, match='测量'):
        freeze_selection(projection, selected, revision_id=selection.revision_id, state_version=2, objective='修改选区')


def body_scope(*names):
    def body(name, *children):
        return dict(name=name, type_id='PartDesign::Body',
                    structure=dict(status='measured', category='body', members=list(children)))

    return dict(
        objects=[body('Stock', 'Base'), body('Insert', 'Section', 'Tool', 'Pad'),
                 dict(name='Base', type_id='Sketcher::SketchObject'),
                 dict(name='Section', type_id='Sketcher::SketchObject'),
                 dict(name='Tool', type_id='Sketcher::SketchObject'),
                 dict(name='Pad', type_id='PartDesign::Pad')],
        selection_context=dict(features=[dict(kernel_name=n) for n in names]))


def feature_plan(*steps):
    operations = [dict(op_id=f'op-{i}', action=action, args=args) for i, (action, args) in enumerate(steps)]
    operations.append(dict(op_id='export', action='document.export', args={'formats':['fcstd', 'step']}))
    return FreeCADOperationPlan(operations=operations)


@pytest.mark.parametrize('action,args,targets', [
    ('pad', dict(profile='Tool', length_mm=5), ['Tool']),
    ('pocket', dict(profile='Tool', length_mm=3), ['Tool']),
    ('hole', dict(profile='Tool', diameter_mm=2, depth_mm=3), ['Tool']),
    ('revolve', dict(profile='Tool', axis='x', angle_deg=60), ['Tool']),
    ('loft', dict(profiles=['Section', 'Tool']), ['Section', 'Tool']),
    ('sweep', dict(profile='Tool', path='Section'), ['Section', 'Tool']),
    ('linear_pattern', dict(originals=['Pad'], axis='x', occurrences=3, length_mm=12), ['Pad']),
    ('polar_pattern', dict(originals=['Pad'], axis='z', occurrences=3, angle_deg=120), ['Pad']),
])
def test_real_owner_of_feature_must_be_authorized(action, args, targets):
    from app.freecad.operation_identity import scope_plan_to_base
    plan = feature_plan(('feature.' + action, dict(args, name='Result')))
    for selected in (targets, ['Stock', *targets]):
        with pytest.raises(SelectionError):
            scope_plan_to_base(plan, body_scope(*selected))
    for selected in (['Insert'], ['Insert', *targets], ['Stock', 'Insert']):
        state = body_scope(*selected)
        scoped = scope_plan_to_base(plan, state)
        assert validate_selected_operations(scoped, state) == {scoped.operations[0].op_id: 'Insert'}


def test_missing_ambiguous_and_mixed_owners_cannot_write():
    state = body_scope('Stock', 'Insert', 'Tool')
    with pytest.raises(SelectionError):
        validate_selected_operations(feature_plan(
            ('feature.loft', dict(name='Mixed', profiles=['Base', 'Section']))), state)
    plan = feature_plan(('feature.pad', dict(name='Unbound', profile='Tool', length_mm=2)))
    for members in ([], ['Tool']):
        invalid = deepcopy(state)
        if members:
            invalid['objects'][0]['structure']['members'].extend(members)
        else:
            invalid['objects'][1]['structure']['status'] = 'unavailable'
        with pytest.raises(SelectionError):
            validate_selected_operations(plan, invalid)


def test_selected_new_sketch_and_derived_pattern_inherit_only_their_actual_container():
    plan = feature_plan(('sketch.create', dict(name='Profile', body='Insert')),
                        ('feature.pocket', dict(name='Cut', profile='Profile', length_mm=4)),
                        ('feature.linear_pattern', dict(name='Copies', originals=['Cut'], axis='y',
                                                        occurrences=3, length_mm=18)))
    with pytest.raises(SelectionError):
        validate_selected_operations(plan, body_scope('Stock'))
    assert validate_selected_operations(plan, body_scope('Stock','Insert')) == {
        'op-0': 'Insert', 'op-1': 'Insert', 'op-2': 'Insert'}


@pytest.mark.asyncio
async def test_staged_result_cannot_replay_a_cross_body_pocket_or_substitute_authorized_source(monkeypatch):
    import hashlib
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment
    from app.agent.durable_planner import DurableAgentPlanner
    from app.models.schemas import ModificationPlan
    from app.workflows.handlers import cad_execution
    from app.workflows.temporal import McadAgentWorkflowV2Request

    revision, source_id = uuid4(), uuid4()
    ctx = OperationContextV1(rule='explicit_rest_operation', source_channel='rest', requested_operation='modify',
        resolved_operation='modify', requested_modeling_backend='freecad', submission_modeling_backend='freecad',
        base_revision_id=revision, base_source_kind='fcstd_artifact', base_source_id=uuid4(), base_source_sha256='a'*64,
        selection_context=dict(revision_id=revision, state_version=1, feature_ids=[uuid4(), uuid4()]))
    request = McadAgentWorkflowV2Request(workflow_run_id=uuid4(), tenant_id=uuid4(), project_id=uuid4(),
        principal_id=uuid4(), branch_id=uuid4(), expected_base_revision_id=revision, expected_state_version=1,
        objective='添加凹槽', operation='modify', modeling_backend='freecad', operation_context=ctx)
    plan = DurableAgentPlanner().compose_modification(request.objective,
        ModificationPlan(description=request.objective, modification_type='add_feature'),
        expected_base_revision_id=revision)
    code = feature_plan(('feature.pocket', dict(profile='Tool', name='Cut', length_mm=2))).model_dump_json()
    digest = hashlib.sha256(code.encode()).hexdigest()
    payload = dict(request.temporal_payload(), plan=plan.temporal_payload(), step=plan.steps[0].model_dump(mode='json'),
        candidate_build_id=str(uuid4()), source_id=str(source_id), source_code=code, source_hash=digest)
    manifest = dict(source_id=str(source_id), source_hash=digest, base_revision_id=str(revision))
    staged = dict(id=uuid4(), result_payload={}, manifest_hash='f'*64, manifest=manifest)

    @asynccontextmanager
    async def transaction(*_):
        yield AsyncMock()

    state = AsyncMock(return_value=body_scope('Stock', 'Tool'))
    monkeypatch.setattr(cad_execution, 'tenant_transaction', transaction)
    monkeypatch.setattr(cad_execution, 'get_staging_manifest_for_step', AsyncMock(return_value=staged))
    monkeypatch.setattr(cad_execution, 'freecad_revision_state', state)

    async def execute():
        return await cad_execution.agent_execute_freecad(payload, backend=None, state_changes=None,
                                                        constraint_validation=None)

    with pytest.raises(ApplicationError, match='Body'):
        await ActivityEnvironment().run(execute)
    state.return_value = body_scope('Insert', 'Tool')
    assert (await ActivityEnvironment().run(execute))['replayed']
    manifest['source_hash'] = 'a'*64
    with pytest.raises(ApplicationError, match='source'):
        await ActivityEnvironment().run(execute)
