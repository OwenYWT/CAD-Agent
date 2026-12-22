import json

import pytest
from pydantic import ValidationError

from app.freecad.inspection import InspectionRequest, inspect_state
from app.freecad.operation_generator import FreeCADOperationGenerator
from tests.test_freecad_operation_generator import _client, _provenance, _valid_plan


def test_inspection_exposes_measured_world_placement_without_reframing():
    from copy import deepcopy
    from app.freecad.semantic_state import bounded_agent_context
    state = {'objects': [{'name': 'Profile', 'type_id': 'Sketcher::SketchObject',
        'global_placement': [1, 0, 0, 7, 0, 0, 1, 8, 0, -1, 0, 9, 0, 0, 0, 1],
        'shape': {'bounds_mm': {'min': [7, 8, -31], 'max': [22, 8, 9]}},
        'inspection': {'geometry': {'items': [], 'total': 0}},
    }, {'name': 'Unknown', 'type_id': 'Part::Feature'}]}
    before = deepcopy(state)
    result = inspect_state(state, InspectionRequest(objects=['Profile', 'Unknown'], fields=['geometry']))
    context = bounded_agent_context(state, target_names=['Profile', 'Unknown'])
    for objects in (result['objects'], context['features']):
        assert objects[0]['global_placement'] == state['objects'][0]['global_placement']
        assert objects[1]['global_placement'] is None
    assert state == before


def test_constraint_inspection_retains_native_expression_ownership():
    from copy import deepcopy
    state={'objects':[{'name':'HoleSketch','type_id':'Sketcher::SketchObject',
        'inspection':{'constraints':{'items':[{'index':0,'name':'center_x',
            'type':'DistanceX','driving':True,'value':30.}], 'total':1}},
        'expressions':{'items':[{'property':'Constraints.center_x',
            'expression':'BaseSketch.Constraints.width / 2'}], 'total':1}}]}
    before=deepcopy(state)
    measured=inspect_state(state,InspectionRequest(objects=['HoleSketch'],fields=['constraints']))
    row=measured['objects'][0]['constraints']['items'][0]
    assert row['expression_bindings']==state['objects'][0]['expressions']['items']
    assert row['edit_policy']=='source_dimension_only'
    assert state==before


def test_existing_expression_driver_is_rejected_before_execution_without_rewriting():
    from copy import deepcopy
    from app.freecad.inspection import validate_constraint_edit_authority
    from app.freecad.contracts import FreeCADOperationPlan
    state={'objects':[{'name':'HoleSketch','inspection':{'constraints':{'items':[
        {'index':0,'name':'center_x','type':'DistanceX','driving':True}]}},
        'expressions':{'items':[{'property':'Constraints[0]',
            'expression':'BaseSketch.Constraints.width / 2'}]}}]}
    plan=FreeCADOperationPlan.model_validate({'operations':[
        {'op_id':'move-hole','action':'sketch.set_constraint','args':{
            'sketch':'HoleSketch','constraint_index':0,'expected_type':'DistanceX','value_mm':40}},
        {'op_id':'export','action':'document.export','args':{'formats':['fcstd','step']}}]})
    before=(deepcopy(state),plan.model_dump())
    with pytest.raises(ValueError,match='BaseSketch.Constraints.width / 2'):
        validate_constraint_edit_authority(plan,state)
    assert (state,plan.model_dump())==before
    state['objects'][0]['expressions']['items']=[]
    validate_constraint_edit_authority(plan,state)


def test_inspection_is_bounded_and_reports_unknown_and_unrecorded_data():
    state={'objects':[{'name':'Hole','properties':{f'p{i}':'x'*4000 for i in range(100)}}]}
    query=InspectionRequest(objects=['Hole','missing'],fields=['properties','constraints'],limit=32)
    result=inspect_state(state,query)
    assert result['objects'][0]['properties']['omitted']>0
    assert len(json.dumps(result))<19000
    assert result['objects'][0]['constraints']['status']=='unavailable'
    assert result['objects'][1]['error']=='object_not_found'
    assert len(state['objects'][0]['properties']['p0'])==4000
    with pytest.raises(ValidationError):
        InspectionRequest(objects=['Hole'],fields=['execute_python'])


@pytest.mark.asyncio
async def test_inventory_and_driver_pages_reach_omitted_objects_without_skipping_inspection():
    inventory = {'inspect': {'fields': ['inventory'], 'offset': 96}}
    detail = {'inspect': {'objects': ['Item99'], 'fields': ['parameters', 'expressions'], 'offset': 32}}
    objects = [{'name': f'Item{i}'} for i in range(100)]
    objects[-1]['expressions'] = {'total': 48, 'items': [{'property': f'Length{i}', 'expression': 'Base.Length'}
                                                        for i in range(34)]}
    state = {'objects': objects, 'parameters': [
        {'object_name': 'Item99', 'id': f'Item99.Driver{i}', 'editable': True, 'unit': 'mm', 'value': i}
        for i in range(35)]}
    client = _client([inventory, _valid_plan(), detail, _valid_plan()])
    result = await FreeCADOperationGenerator(client=client, provenance_reader=_provenance)._complete(
        user_payload={'task': 'modify'}, generator_kind='freecad_operations',
        output_formats=('step','stl'), base_state=state)
    listing, inspection = result.provenance['inspection_calls']
    assert client.completions.calls == 4
    assert listing['result']['inventory']['items'][-1]['name'] == 'Item99'
    assert listing['result']['inventory']['total'] == 100
    measured = inspection['result']['objects'][0]
    assert measured['parameters']['items'] == state['parameters'][32:]
    assert measured['expressions']['recorded'] == 34 and measured['expressions']['total'] == 48
    assert measured['expressions']['items'][-1]['property'] == 'Length33'
    with pytest.raises(ValidationError):
        InspectionRequest(fields=['parameters'])
    with pytest.raises(ValidationError):
        InspectionRequest(objects=['Item99'], fields=['inventory', 'constraints'])


@pytest.mark.asyncio
async def test_agent_executes_inspection_before_returning_existing_model_plan():
    query={'inspect':{'objects':['Pad'],'fields':['properties']}}
    client=_client([query,_valid_plan()])
    state={'objects':[{'name':'Pad','properties':{'Length':'10.00 mm'}}]}
    result=await FreeCADOperationGenerator(client=client,provenance_reader=_provenance)._complete(
        user_payload={'task':'modify'},generator_kind='freecad_operations',
        output_formats=('step','stl'),base_state=state)
    evidence=result.provenance['inspection_calls'][0]['result']
    assert evidence['objects'][0]['properties']['items']==[{'name':'Length','value':'10.00 mm'}]
    assert '10.00 mm' in client.completions.kwargs[1]['messages'][-1]['content']
    assert client.completions.calls==2


@pytest.mark.asyncio
async def test_agent_cannot_silently_skip_required_inspection():
    client=_client([_valid_plan(),_valid_plan()])
    with pytest.raises(ValueError,match='did not return a valid plan'):
        await FreeCADOperationGenerator(client=client,provenance_reader=_provenance)._complete(
            user_payload={'task':'modify'},generator_kind='freecad_operations',
            output_formats=('step','stl'),base_state={'objects':[]})


@pytest.mark.asyncio
async def test_rejected_early_plan_can_recover_through_checkpoint_inspection():
    early_plan=_valid_plan()
    query={'inspect':{'objects':['Pad'],'fields':['properties']}}
    client=_client([early_plan,query,_valid_plan()])
    state={'objects':[{'name':'Pad','properties':{'Length':'10.00 mm'}}]}
    result=await FreeCADOperationGenerator(client=client,provenance_reader=_provenance)._complete(
        user_payload={'task':'modify'},generator_kind='freecad_operations',
        output_formats=('step','stl'),base_state=state)
    assert client.completions.calls==3
    messages=client.completions.kwargs[-1]['messages']
    assert 'freecad_inspect' in json.loads(messages[1]['content'])['next_response']
    assert json.loads(messages[2]['content'])==early_plan
    assert messages[2]['role']=='assistant'
    assert 'Do not return an operation plan' in messages[3]['content']
    measurement=json.loads(messages[-1]['content'])
    assert measurement['inspection_result']['objects'][0]['properties']['items']==[
        {'name':'Length','value':'10.00 mm'}]
    assert 'remaining_inspection_queries' not in measurement
    assert result.provenance['inspection_calls'][0]['request']['objects']==['Pad']
    assert result.provenance['inspection_calls'][0]['result']==measurement['inspection_result']
