"""Real native edit counterexamples; preserve FCStd and STEP for inspection."""
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, '/opt/cad-agent')
import FreeCAD as App
import Part
import Sketcher
import freecad_entry as runner
from freecad_parameter_probe import run_probe

root = Path('/sandbox/output')
fixture = json.loads(Path('/sandbox/input/parameter-dependency.json').read_text())
evidence = []


def execute(plan, base=None):
    return runner.run_task({'schema_version': 'mcad-capability-task.v1', 'capability': 'freecad',
        'operation': 'execute', 'inputs': {'base': base} if base else {}, 'params': {'plan': plan}})


def mutation(ops, name):
    return {'schema_version': 'freecad-operation-plan.v1', 'document_name': name,
        'operations': [*ops, {'op_id': name+'-export', 'action': 'document.export',
            'args': {'formats': ['fcstd', 'step'], 'basename': name}}]}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def profile_plate(linked):
    ops = []
    def add(action, **args):
        ops.append({'op_id':'p-'+str(len(ops)),'action':action,'args':args})
    add('sketch.create', name='StockSketch', body='Body')
    add('sketch.add_profile', sketch='StockSketch', geometry={
        'kind':'rectangle', 'corner':{'x':-34,'y':-18}, 'width_mm':68, 'height_mm':36})
    add('feature.pad', name='StockPad', profile='StockSketch', length_mm=6)
    add('sketch.create', name='CutProfile', body='Body', offset_mm=6)
    add('sketch.add_profile', sketch='CutProfile', geometry={
        'kind':'circle', 'center':{'x':0,'y':0}, 'radius_mm':3}, **({'center_of':'StockSketch'} if linked else {}))
    add('feature.hole', name='CenterHole', profile='CutProfile', diameter_mm=6, through_all=True)
    saved = execute(mutation(ops, 'linked' if linked else 'fixed'))['files']['fcstd']
    for start, value in [(68,80),(68,100),(36,44)]:
        doc = App.openDocument(saved)
        sketch = doc.StockSketch
        index = next(i for i,c in enumerate(sketch.Constraints) if c.Type=='Distance' and abs(c.Value-start)<1e-7)
        sketch.setDatum(index, App.Units.Quantity(f'{value} mm'))
        doc.recompute()
        shape = doc.Body.Shape
        assert shape.isValid() and len(shape.Solids)==1
        centers = [e.Curve.Center for e in shape.Edges if isinstance(e.Curve,Part.Circle)]
        drift = max(math.hypot(p.x-shape.BoundBox.Center.x,p.y-shape.BoundBox.Center.y) for p in centers)
        assert abs(drift-(0 if linked else (value-start)/2)) < 1e-6, drift
        evidence.append({'case':'profile-center', 'linked':linked,'before':start,'after':value,'drift_mm':drift})
        App.closeDocument(doc.Name)


profile_plate(False)
profile_plate(True)
blocked = mutation([{'op_id':'program','action':'api.execute','args':{'source':'pass'}}], 'blocked')
blocked['operations'][-1]['args']['objects']=['Stock']
os.environ['FREECAD_ALLOW_PROGRAMS']='0'
try:
    execute(blocked)
except runner.FreeCADRunnerError as exc:
    assert exc.code == 'freecad_program_disabled', exc
else:
    raise AssertionError('unapproved program ran in FreeCAD')
finally:
    del os.environ['FREECAD_ALLOW_PROGRAMS']


plate = execute(fixture['plate'])
doc = App.openDocument(plate['files']['fcstd'])
doc.Body.Placement.Base = App.Vector(13, -7, 11)
doc.recompute()
width = next(i for i,c in enumerate(doc.BaseSketch.Constraints) if c.Type=='Distance' and abs(c.Value-60)<1e-7)
doc.saveAs('/sandbox/input/plate.FCStd'); App.closeDocument(doc.Name)
before = digest('/sandbox/input/plate.FCStd')
shutil.copyfile('/sandbox/input/plate.FCStd', root/'plate-before.FCStd')
changed = execute(mutation([{'op_id': 'widen', 'action': 'sketch.set_constraint', 'args': {
    'sketch': 'BaseSketch', 'constraint_index': width, 'expected_type': 'Distance', 'value_mm': 80}}], 'wide'), 'plate.FCStd')
doc = App.openDocument(changed['files']['fcstd']); doc.recompute()
shape = Part.read(changed['files']['step'])
circles = [edge.Curve for edge in shape.Edges if isinstance(edge.Curve, Part.Circle) and abs(edge.Curve.Radius-3)<1e-7]
assert circles and abs(shape.BoundBox.XLength-80)<1e-7
center_x = circles[0].Center.x
centered = abs(center_x - (shape.BoundBox.XMin+shape.BoundBox.XMax)/2)<1e-7
assert digest('/sandbox/input/plate.FCStd') == before
evidence.append({'case': 'V01', 'centered_after_width_change': centered, 'hole_world_x': center_x,
    'expected_world_x': 53., 'before_sha256': before, 'after_sha256': digest(changed['files']['fcstd']),
    'width_constraint_index': width, 'hole_diameter_unchanged': True, 'saved_and_reopened': True})
App.closeDocument(doc.Name)

operations = []
def add(action, **args):
    operations.append({'op_id': 'tube-'+str(len(operations)), 'action': action, 'args': args})
add('sketch.create', name='Annulus')
for radius in (5,4):
    add('sketch.add_profile', sketch='Annulus', geometry={'kind': 'circle', 'center': {'x': 0, 'y': 0}, 'radius_mm': radius})
add('feature.pad', name='Tube', profile='Annulus', length_mm=10)
pipe = execute(mutation(operations, 'tube'))
doc = App.openDocument(pipe['files']['fcstd'])
indices = {int(c.Value): i for i,c in enumerate(doc.Annulus.Constraints) if c.Type=='Radius'}
doc.saveAs('/sandbox/input/tube.FCStd'); App.closeDocument(doc.Name)
before = digest('/sandbox/input/tube.FCStd')
shutil.copyfile('/sandbox/input/tube.FCStd', root/'tube-before.FCStd')
for order in ((4,5),(5,4)):
    ops = [{'op_id': 'radius-'+str(old), 'action': 'sketch.set_constraint', 'args': {
        'sketch': 'Annulus', 'constraint_index': indices[old], 'expected_type': 'Radius', 'value_mm': old+2}}
        for old in order]
    try:
        result = execute(mutation(ops, 'tube'+str(order[0])), 'tube.FCStd')
        shape = Part.read(result['files']['step'])
        assert shape.isValid() and len(shape.Solids)==1 and abs(shape.Volume - math.pi*(49-36)*10)<1e-5
        passed, error = True, None
    except runner.FreeCADRunnerError as exc:
        passed, error = False, {'code': exc.code, 'message': str(exc), 'op_id': exc.op_id}
    assert digest('/sandbox/input/tube.FCStd') == before
    evidence.append({'case': 'V02', 'order': list(order), 'passed': passed, 'error': error,
        'before_sha256': before, 'input_unchanged': True})

# The two arcs are not tangent-constrained. Reversing just the dimensions
# otherwise returns to a different, still valid solution of the same sketch.
doc = App.newDocument('Channel')
body = doc.addObject('PartDesign::Body', 'ChannelBody')
section = body.newObject('Sketcher::SketchObject', 'Section')
vertices = [(15,17.5), (-36,17.5), (-36,-30), (15,-30), (15,-20), (-27,-20),
            (-30,-17), (-30,9.5), (-27,12.5), (15,12.5)]
for i, start in enumerate(vertices):
    if i in (5, 7):
        center, angle = ((-27,-17), math.pi) if i == 5 else ((-27,9.5), math.pi/2)
        curve = Part.ArcOfCircle(Part.Circle(App.Vector(*center), App.Vector(0,0,1), 3), angle, angle+math.pi/2)
    else:
        curve = Part.LineSegment(App.Vector(*start), App.Vector(*vertices[(i+1)%10]))
    section.addGeometry(curve, False)
C = Sketcher.Constraint
section.addConstraint([C('Coincident', i, 1 if i in (5,7) else 2, (i+1)%10,
                         2 if i in (4,6) else 1) for i in range(10)]
                      + [C('Horizontal', i) for i in (0,2,4,8)] + [C('Vertical', i) for i in (1,3,6,9)]
                      + [C('Radius', i, 3.) for i in (5,7)])
for i, axis in [(0,0),(0,1),(1,0),(2,1),(3,0),(4,1),(6,0),(8,1)]:
    section.addConstraint(C(('DistanceX','DistanceY')[axis], i, 1, float(vertices[i][axis])))
pad = body.newObject('PartDesign::Pad', 'ChannelPad')
pad.Profile, pad.Length = section, 40
doc.recompute()
original = pad.Shape.copy()
assert original.isValid() and not section.FullyConstrained
doc.saveAs('/sandbox/input/channel.FCStd')
App.closeDocument(doc.Name)


def channel_edit(tag, delta):
    return [{'op_id': tag+str(index), 'action': 'sketch.set_constraint', 'args': {
        'sketch': 'Section', 'constraint_index': index, 'expected_type': 'DistanceY', 'value_mm': value+delta}}
        for index, value in [(27,12.5),(21,17.5)]]


forward = channel_edit('move', 7)
original_hash = digest('/sandbox/input/channel.FCStd')
try:
    execute(mutation(forward[:1], 'crossed'), 'channel.FCStd')
except runner.FreeCADRunnerError as exc:
    assert exc.code == 'profile_geometry_invalid'
else:
    raise AssertionError('a genuinely crossed profile passed validation')
edited = execute(mutation(forward, 'opened'), 'channel.FCStd')
assert digest('/sandbox/input/channel.FCStd') == original_hash
assert [row['op_id'] for row in edited['operations'][:2]] == ['move27', 'move21']
assert Part.read(edited['files']['step']).Volume > original.Volume
base = Path('/sandbox/input/base.FCStd')
shutil.copyfile(edited['files']['fcstd'], base)
before = digest(base)
inverse = channel_edit('restore', 0)
run_probe({'inputs': {'base': base.name}, 'params': {
    'schema_version': 'freecad-parameter-probe.v1', 'source_hash': '1'*64, 'fcstd_sha256': before,
    'objects': ['ChannelPad'], 'cases': [[{'action': op['action'], 'args': op['args']} for op in inverse]]}},
    base.parent, root, dispatch=runner.DISPATCH, validate=runner._validate_document)
trial = json.loads((root/'probe.json').read_text())['cases'][0]
assert abs(trial['measurements'][0]['volume_mm3'] - original.Volume) < 1e-6
restored = execute(mutation(inverse, 'restored'), base.name)
shape = Part.read(restored['files']['step'])
difference = shape.cut(original).Volume + original.cut(shape).Volume
assert shape.isValid() and abs(difference) < 1e-6 and digest(base) == before
evidence.append({'case': 'underconstrained-inverse', 'passed': True, 'inverse_difference_mm3': difference,
                 'invalid_profile_rejected': True, 'probe_and_execution_agree': True})

# Raw operation order remains explicit. Reject an unsafe shaft-first edit
# before FreeCAD silently replaces custom entrance dimensions. The structured
# batch compiler's input-order independence is also exercised through HTTP.
from freecad_state_projector import project_parameters
operations = []
for name, z, radius in [('Disc',0,15),('BoreProfile',12,2)]:
    add('sketch.create',name=name,frame={'origin':{'x':0,'y':0,'z':z},'normal':[0,0,1],'x_axis':[1,0,0]})
    add('sketch.add_profile',sketch=name,geometry={'kind':'circle','center':{'x':0,'y':0},'radius_mm':radius})
    if name=='Disc':
        add('feature.pad',name='DiscPad',profile=name,length_mm=12)
add('feature.hole',name='Bore',profile='BoreProfile',diameter_mm=4,through_all=True,
    cut={'kind':'counterbore','diameter_mm':8,'depth_mm':3})
bore=execute(mutation(operations,'counterbore'))
doc=App.openDocument(bore['files']['fcstd'])
editable={p['property_name'] for p in project_parameters(doc.Bore) if p['editable']}
assert {'Diameter','HoleCutDiameter'}<=editable
doc.saveAs('/sandbox/input/bore.FCStd'); App.closeDocument(doc.Name)
before=digest('/sandbox/input/bore.FCStd')
shutil.copyfile('/sandbox/input/bore.FCStd',root/'bore-before.FCStd')
for order in [('Diameter','HoleCutDiameter'),('HoleCutDiameter','Diameter')]:
    ops=[{'op_id':'joint-'+name.lower(),'action':'property.set','args':{
        'object':'Bore','property':name,'value':10 if name=='Diameter' else 12,
        'expected_property_type':'App::PropertyLength','unit':'mm'}} for name in order]
    try:
        result=execute(mutation(ops,'joint_'+order[0].lower()),'bore.FCStd')
    except runner.FreeCADRunnerError as exc:
        assert order[0]=='Diameter' and exc.code=='parameter_value_out_of_range'
        assert digest('/sandbox/input/bore.FCStd')==before
        evidence.append({'case':'V02-supported-property-set','order':list(order),'passed':True,
            'unsafe_raw_order_rejected':True,'diagnostic':exc.code,
            'before_sha256':before,'input_unchanged':True})
        continue
    assert order[0]=='HoleCutDiameter', 'unsafe raw order silently changed custom dimensions'
    doc=App.openDocument(result['files']['fcstd'])
    assert doc.Bore.Diameter.Value==10 and doc.Bore.HoleCutDiameter.Value==12
    assert doc.Bore.HoleCutDepth.Value==3
    shape=Part.read(result['files']['step'])
    assert shape.isValid() and len(shape.Solids)==1
    assert abs(shape.Volume-math.pi*(15**2*12-5**2*9-6**2*3))<1e-5
    App.closeDocument(doc.Name)
    assert digest('/sandbox/input/bore.FCStd')==before
    evidence.append({'case':'V02-supported-property-set','order':list(order),'passed':True,
        'before_sha256':before,'input_unchanged':True,'custom_depth_preserved':True,
        'final_step_volume_mm3':shape.Volume})

Path('/sandbox/output/dependency-evidence.json').write_text(json.dumps(evidence, indent=2))
if os.getenv('CAD_DEPENDENCY_EVIDENCE_DIR'):
    destination = Path(os.environ['CAD_DEPENDENCY_EVIDENCE_DIR'])
    destination.mkdir(parents=True, exist_ok=True)
    # Export artifacts without changing metadata on the host-owned mount root.
    for artifact in root.iterdir():
        target = destination / artifact.name
        if artifact.is_dir():
            shutil.copytree(artifact, target, dirs_exist_ok=True)
        else:
            shutil.copy2(artifact, target)
print('CAD_PARAMETER_DEPENDENCIES_CONTRACT=' + json.dumps(evidence))
if os.getenv('CAD_EXPECT_BASELINE_FAILURES') != '1':
    assert centered, 'V01: width changed but hole did not remain centered'
    assert all(row.get('passed', True) for row in evidence), 'V02: a legal final parameter batch was rejected'
