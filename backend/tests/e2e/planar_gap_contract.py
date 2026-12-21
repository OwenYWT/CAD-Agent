"""Independent BRep selection: never choose the faces by the requested result."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import hashlib

sys.path.insert(0, '/opt/cad-agent')
import cadquery as cq
from feature_verification import measure_checks


def check(nominal=25, axis=None):
    return {'check_id': 'gap', 'kind': 'planar_gap', 'nominal': nominal,
            'scope': {'axis': axis} if axis else {}}


def bracket(gap=25):
    outer = cq.Solid.makeBox(50, gap+10, 20, cq.Vector(-25, -gap/2-5, 0))
    opening = cq.Solid.makeBox(40, gap, 20, cq.Vector(-15, -gap/2, 0))
    return outer.cut(opening).clean()


part = bracket()
def shape_digest(shape):
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory)/'source.brep')
        shape.exportBrep(path)
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

original_shape_digest = shape_digest(part)
report = {}
for nominal in (25, 24):
    row = measure_checks(part, [check(nominal)])[0]
    assert row['outcome'] == ('passed' if nominal == 25 else 'failed'), row
    assert abs(row['measured'][0]-25) < 1e-7 and not row['details']['selection_uses_nominal']
report['nominal_does_not_select_faces'] = True
rotated = part.rotate((0, 0, 0), (1, 1, 1), 37).translate((77, -93, 42))
row = measure_checks(rotated, [check()])[0]
assert row['outcome'] == 'passed', row
report['translation_rotation_invariant'] = True
multiple = cq.Compound.makeCompound([part.copy(), bracket(30).translate((80, 0, 0))])
row = measure_checks(multiple, [check(axis=[0, 1, 0])])[0]
assert row['outcome'] == 'indeterminate', row
assert row['details']['error_code'] == 'acceptance_scope_invalid'
report['multiple_gaps_are_not_resolved_by_nominal'] = True
datum = {'check_id': 'opening', 'kind': 'planar_gap', 'scope': {'axis':[0,1,0], 'gap_datum_mm':[0,0,10]},
         'comparison': {'op':'eq','value':30,'unit':'mm'}}
protected = {'check_id':'fixed', 'kind':'unchanged_material',
             'scope':{'region_min_mm':[-30,-25,-1], 'region_max_mm':[30,25,21]},
             'comparison':{'op':'eq','value':0,'unit':'mm3'}}
context = {'schema_version':'measurement-context.v1','base_revision_id':'base',
           'checkpoint_manifest_id':'current','artifact_sha256s':['a'*64],
           'baseline_step':{'revision_id':'base','sha256':'b'*64}}
def inspect_edit(candidate, checks):
    return measure_checks(candidate, checks, acceptance_version='engineering-acceptance.v2',
        comparison_policy_id='occt-confusion-v1', baseline_shape=part, binding_context=context,
        acceptance_digest='c'*64,artifact_sha256='a'*64)

# Select away from the mating interface. A contact, penetration and separation
# have the same member identities and must be measured with the same selectors.
left = cq.Solid.makeBox(10, 10, 10)
pair = {'check_id': 'joint', 'kind': 'interference_volume',
        'scope': {'component_pair': [{'min_mm':[1,1,1], 'max_mm':[2,2,2]},
                                     {'min_mm':[15,1,1], 'max_mm':[16,2,2]}]},
        'comparison': {'op':'eq', 'value':0, 'unit':'mm3'}}
for x in (9, 10, 11):
    joint = cq.Compound.makeCompound([left, left.translate((x,0,0))])
    joint_row, = inspect_edit(joint, [pair])
    assert joint_row['outcome'] == ('failed' if x == 9 else 'passed'), joint_row
    assert abs(joint_row['measured'][0] - (100 if x == 9 else 0)) < 1e-6
ambiguous = deepcopy(pair)
ambiguous['scope']['component_pair'][0]['max_mm'][0] = 17
for solid, probe in ((joint, ambiguous), (left, pair), (cq.Solid.makeBox(20,10,10), pair)):
    invalid, = inspect_edit(solid, [probe])
    assert invalid['outcome'] == 'indeterminate', invalid
report['component_pair'] = True

candidate_digest = shape_digest(multiple)
gap, fixed = inspect_edit(multiple, [datum, protected])
assert shape_digest(part) == original_shape_digest and shape_digest(multiple) == candidate_digest
assert gap['measured'] == [25] and gap['outcome']=='failed' and fixed['outcome']=='passed'
datum['scope']['gap_datum_mm']=[80,0,10]
assert inspect_edit(multiple,[datum])[0]['outcome']=='passed'
datum['scope']['gap_datum_mm']=[80,15,10]
assert inspect_edit(multiple,[datum])[0]['outcome']=='indeterminate'
wrong = multiple.cut(cq.Solid.makeCylinder(2,20,cq.Vector(-20,0,0)))
assert inspect_edit(wrong,[protected])[0]['outcome']=='failed'
assert inspect_edit(multiple,[dict(protected,scope={'region_min_mm':[34,0,0],
    'region_max_mm':[35,1,1]})])[0]['outcome']=='indeterminate'
report['frozen_gap_and_protected_material'] = True
restoration = dict(protected, scope={'restore_revision_id': 'base'})
assert inspect_edit(part.copy(), [restoration])[0]['outcome'] == 'passed'
assert inspect_edit(multiple, [restoration])[0]['outcome'] == 'failed'
assert inspect_edit(part.copy(), [dict(restoration, scope={'restore_revision_id': 'other'})])[0]['outcome'] == 'indeterminate'
report['restored_material_and_wrong_target'] = True
envelope = dict(protected, kind='interference_volume',
                scope={'region_min_mm':[-15,-12.5,0], 'region_max_mm':[35,12.5,20]})
assert inspect_edit(part, [envelope])[0]['outcome'] == 'passed'
off_axis = cq.Solid.makeBox(6, 3, 6, cq.Vector(27, 9.5, 11))
collision = inspect_edit(cq.Compound.makeCompound([part.copy(), off_axis]), [envelope])[0]
assert collision['outcome'] == 'failed' and abs(collision['measured'][0]-108) < 1e-6
rest = dict(protected, scope={'allowed_change': {'min_mm':[54,-25,-1], 'max_mm':[106,25,21]}})
assert inspect_edit(multiple,[rest])[0]['outcome'] == 'passed'
assert inspect_edit(wrong,[rest])[0]['outcome'] == 'failed'
# Preserve geometry outside a local edit, including empty space beside a
# member and a separate part whose volume alone cannot prove its position.
def ring(radius):
    return cq.Solid.makeCylinder(5, 3, cq.Vector(45, 0, 0)).cut(
        cq.Solid.makeCylinder(radius, 3, cq.Vector(45, 0, 0)))
assembly = cq.Compound.makeCompound([part.copy(), ring(2)])
def preserved(candidate):
    return measure_checks(candidate, [rest], acceptance_version='engineering-acceptance.v2',
        comparison_policy_id='occt-confusion-v1', baseline_shape=assembly, binding_context=context,
        acceptance_digest='c'*64, artifact_sha256='a'*64)[0]
assert preserved(cq.Compound.makeCompound([multiple, ring(2)]))['outcome'] == 'passed'
for changed in (multiple, cq.Compound.makeCompound([multiple, ring(3)]),
                cq.Compound.makeCompound([multiple, ring(2).translate((.5,0,0))]),
                cq.Compound.makeCompound([multiple, ring(2), cq.Solid.makeBox(1,1,1,cq.Vector(25,14,0))])):
    result = preserved(changed)
    assert result['outcome'] == 'failed' and result['measured'][0] > 0, result
report['multi_solid_edit_preserves_members_and_voids'] = True
# A full-base exclusion can still prove absence of additions beyond the
# edit envelope. An interior preservation check has a separate purpose.
enclosing = dict(protected, scope={'allowed_change': {'min_mm':[-30,-25,-1], 'max_mm':[30,25,21]}})
empty, = inspect_edit(part.copy(), [enclosing])
assert empty['outcome'] == 'passed' and empty['details']['material_difference']['base_mm3'] == 0
assert inspect_edit(multiple, [enclosing])[0]['outcome'] == 'failed'
report['empty_edit_complement_detects_additions'] = True


def plate(radius):
    return cq.Solid.makeBox(68,36,6,cq.Vector(-34,-18,0)).cut(cq.Solid.makeCylinder(radius,6))
keep = dict(protected, scope={'allowed_change': {'start_mm':[0,0,0], 'end_mm':[0,0,6], 'radius_mm':4}})
def check_outside_bore(solid):
    return measure_checks(solid,[keep], acceptance_version='engineering-acceptance.v2',
        comparison_policy_id='occt-confusion-v1', baseline_shape=plate(3), binding_context=context,
        acceptance_digest='c'*64,artifact_sha256='a'*64)[0]
assert check_outside_bore(plate(4))['outcome']=='passed'
outside = plate(4).cut(cq.Solid.makeCylinder(.1,6,cq.Vector(3.5,2.2,0)))
assert check_outside_bore(outside)['outcome']=='failed'
assert check_outside_bore(plate(4.1))['outcome']=='failed'
def bevel(diameter=8, setback=1, selector=None, mouth=False):
    block = cq.Workplane("XY").box(68,36,6,centered=(True,True,False))
    result = block.edges(selector).chamfer(setback).faces(">Z").workplane().hole(diameter)
    return result.edges("%Circle").chamfer(.3).val() if mouth else result.val()
def check_bevel(candidate, enlarge=True):
    scope = dict(keep['scope']) if enlarge else {}
    scope['outer_chamfer_mm'] = 1
    return measure_checks(candidate, [dict(protected, scope=scope)],
        acceptance_version='engineering-acceptance.v2', comparison_policy_id='occt-confusion-v1',
        baseline_shape=plate(3), binding_context=context,
        acceptance_digest='c'*64,artifact_sha256='a'*64)[0]
result = check_bevel(bevel())
assert result['outcome'] == 'passed', result
assert len(result['details']['material_difference']['baseline_edges']) == 12
assert check_bevel(bevel(6), False)['outcome'] == 'passed'
for candidate in (bevel(6), bevel(8.2), bevel(selector='>Z'), bevel(setback=.8), bevel(mouth=True)):
    assert check_bevel(candidate)['outcome'] == 'failed'
report['outer_chamfer_and_bore_mouth'] = True
assert shape_digest(part) == original_shape_digest
report['mating_volume_and_edit_complement'] = True
obstruction = cq.Solid.makeBox(10, 2, 10, cq.Vector(-5, -1, 5))
row = measure_checks(cq.Compound.makeCompound([part.copy(), obstruction]), [check(axis=[0, 1, 0])])[0]
assert row['outcome'] == 'indeterminate', row
report['obstructed_gap_not_certified'] = True
boundary = {'check_id': 'legacy', 'kind': 'surface_clearance', 'nominal': 25,
            'scope': {'centers_mm': [[25, -12.5, 10], [25, 12.5, 10]]}}
row = measure_checks(part, [boundary])[0]
assert row['outcome'] == 'indeterminate' and row['details']['error_code'] == 'acceptance_scope_invalid', row
report['ambiguous_legacy_selection_is_not_rewritten'] = True

for label, lo, hi in [
    ('outside', [100, 100, 100], [110, 110, 110]),
    ('one_side', [-10, -13, 1], [10, -12, 19]),
    ('inside_void', [-10, -2, 1], [10, 2, 19]),
    ('line_contact', [25, -13, 1], [26, 13, 19]),
    ('point_contact', [25, -13, 20], [26, 13, 21]),
]:
    scoped = {**check(), 'scope': {'axis': [0, 1, 0], 'region_min_mm': lo, 'region_max_mm': hi}}
    row = measure_checks(part, [scoped])[0]
    assert row['outcome'] == 'indeterminate', row
    assert row['details']['error_code'] == 'acceptance_scope_invalid', row
    assert row['details']['reason'] == 'no_pair', row
    assert row['details']['cad_source_repair_allowed'] is False
    report['empty_crop_' + label] = row['details']
scoped = {**check(30), 'scope': {'axis': [0, 1, 0], 'region_min_mm': [60, -20, 1], 'region_max_mm': [100, 20, 19]}}
row = measure_checks(multiple, [scoped])[0]
assert row['outcome'] == 'passed' and abs(row['measured'][0] - 30) < 1e-7, row
report['earlier_empty_pair_does_not_hide_later_valid_pair'] = True

no_overlap = cq.Compound.makeCompound([
    cq.Solid.makeBox(5, 5, 5), cq.Solid.makeBox(5, 5, 5, cq.Vector(10, 15, 0))])
row = measure_checks(no_overlap, [check(axis=[0,1,0])])[0]
assert row['outcome']=='indeterminate' and row['details']['reason']=='no_pair', row
assert row['details']['empty_intersections'] > 0, row
report['projected_faces_do_not_overlap'] = True

# Failure injection at the OCCT boundary, retaining real source BReps. A failed
# builder must never be treated as the successful zero-material case above.
from unittest.mock import patch
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
class InterruptedBoolean:
    def __init__(self):
        self.builder = BRepAlgoAPI_Common()
    def __getattr__(self, name):
        return getattr(self.builder, name)
    def Build(self):
        return None  # Simulate interruption before OCCT marks its result done.

with patch('OCP.BRepAlgoAPI.BRepAlgoAPI_Common', InterruptedBoolean):
    row = measure_checks(part, [check()])[0]
assert row['outcome']=='indeterminate', row
assert row['details']['error_code']=='acceptance_measurement_failed', row
assert row['details']['cad_source_repair_allowed'] is False, row
assert row['details']['stage']=='projected_overlap', row
assert shape_digest(part) == original_shape_digest
report['native_boolean_failure_is_not_empty_and_source_is_unchanged'] = True

# Consume the actual repaired FreeCAD result, not a substitute generated in CadQuery.
with tempfile.TemporaryDirectory() as folder:
    step = str(Path(folder)/'repaired.step')
    process = subprocess.run(['/opt/freecad/bin/FreeCADCmd', '-c',
        "exec(compile(open('/tests/freecad_scoped_repair_contract.py').read(),'/tests/freecad_scoped_repair_contract.py','exec'))"],
        env={**os.environ, 'SCOPED_STEP_OUTPUT': step}, text=True, capture_output=True)
    assert process.returncode == 0 and 'CAD_SCOPED_REPAIR_CONTRACT=' in process.stdout and 'Traceback' not in process.stdout+process.stderr, (process.stdout+process.stderr)[-5000:]
    actual = cq.importers.importStep(step).val()
    ambiguous = measure_checks(actual, [check(axis=[0, 0, 1])])[0]
    assert ambiguous['outcome'] == 'indeterminate', ambiguous
    report['native_two_openings_require_explicit_scope'] = True
    payload = json.loads(Path('/sandbox/input/scoped-repair.json').read_text())
    original = deepcopy(payload['acceptance'])
    row = measure_checks(actual, original['checks'])[0]
    assert row['outcome'] == 'passed' and abs(row['measured'][0]-25) < 1e-7, row
    assert original == payload['acceptance']
    report['native_repair_saved_step_gap_mm'] = row['measured'][0]
print('CAD_PLANAR_GAP_CONTRACT=' + json.dumps(report))
