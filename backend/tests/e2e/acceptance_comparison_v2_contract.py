"""Real native FCStd -> STEP -> independent v2 predicate verification."""
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile

import cadquery as cq
from feature_verification import measure_checks
from geometry_validation import validate_geometry_files


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    native = root / 'model.FCStd'
    step = root / 'model.step'
    program = f'''
import FreeCAD as App, Part
doc = App.newDocument('AcceptanceV2')
body = doc.addObject('PartDesign::Body', 'Body')
feature = body.newObject('PartDesign::Feature', 'Bracket')
feature.Shape = Part.makeBox(50, 35, 20).cut(Part.makeBox(40, 25, 20, App.Vector(10, 5, 0)))
doc.recompute()
assert feature.Shape.isValid() and len(feature.Shape.Solids) == 1
doc.saveAs({str(native)!r})
App.closeDocument(doc.Name)
reopened = App.openDocument({str(native)!r})
reopened.recompute()
Part.export([reopened.getObject('Body')], {str(step)!r})
print('NATIVE_ACCEPTANCE_V2_SAVED')
'''
    script = root / 'native.py'
    script.write_text(program)
    result = subprocess.run(['/opt/freecad/bin/FreeCADCmd', '-c',
        f"exec(compile(open({str(script)!r}).read(), {str(script)!r}, 'exec'))"], capture_output=True, text=True)
    assert result.returncode == 0 and 'NATIVE_ACCEPTANCE_V2_SAVED' in result.stdout and 'Traceback' not in result.stdout + result.stderr, result.stdout + result.stderr
    before = hashlib.sha256(step.read_bytes()).hexdigest()
    shape = cq.importers.importStep(str(step)).val()
    cases = [({'op': 'eq', 'value': 25., 'unit': 'mm'}, 'passed'),
             ({'op': 'eq', 'value': 20., 'unit': 'mm'}, 'failed'),
             ({'op': 'ge', 'lower': 5., 'unit': 'mm'}, 'passed'),
             ({'op': 'ge', 'lower': 26., 'unit': 'mm'}, 'failed'),
             ({'op': 'le', 'upper': 30., 'unit': 'mm'}, 'passed'),
             ({'op': 'le', 'upper': 24., 'unit': 'mm'}, 'failed'),
             ({'op': 'range', 'lower': 24., 'upper': 26., 'unit': 'mm'}, 'passed')]
    evidence = []
    for comparison, expected in cases:
        row = measure_checks(shape, [{'check_id': 'gap', 'kind': 'planar_gap', 'comparison': comparison}],
            acceptance_version='engineering-acceptance.v2', comparison_policy_id='occt-confusion-v1')[0]
        assert row['outcome'] == expected and abs(row['measured'][0] - 25) < 1e-7, row
        assert row['details']['comparison'] == comparison
        assert row['details']['verification_scope'] == 'cad_geometry'
        evidence.append(row)
    legacy = measure_checks(shape, [{'check_id': 'gap', 'kind': 'planar_gap', 'nominal': 25.}])[0]
    assert legacy['outcome'] == 'passed' and 'comparison' not in legacy['details']
    assert hashlib.sha256(step.read_bytes()).hexdigest() == before
    acceptance = {'schema_version':'engineering-acceptance.v2', 'objective':'夹口25mm',
        'comparison_policy_id':'occt-confusion-v1', 'verification_scope':'cad_geometry',
        'checks':[{'check_id':'gap','kind':'planar_gap','required':True,'scope':{'frame':'world'},
                   'comparison':{'op':'eq','value':25.,'unit':'mm'}}]}
    context = {'schema_version':'measurement-context.v1', 'base_revision_id':'native-base',
               'checkpoint_manifest_id':'native-current', 'artifact_sha256s':[before]}
    report = validate_geometry_files([{'role':'model','format':'step','path':str(step)}],
        acceptance=acceptance, measurement_context=context)
    assert report['outcome']=='passed', report
    # A measurement capability gap cannot be repaired by editing CAD source,
    # even when a separately measurable dimension is also wrong. Preserve both
    # diagnostics while agreeing with the host's acceptance_outcome policy.
    unavailable = json.loads(json.dumps(acceptance))
    unavailable['checks'][0]['comparison']['value'] = 20.
    for field in ('verification_limits', 'unresolved'):
        blocked = {**unavailable, field: ['Required criterion is unavailable']}
        unresolved_report = validate_geometry_files([{'role':'model','format':'step','path':str(step)}],
            acceptance=blocked, measurement_context=context)
        assert unresolved_report['acceptance']['evidence'][0]['outcome'] == 'failed'
        assert unresolved_report['outcome'] == 'indeterminate', unresolved_report
        assert unresolved_report['acceptance_contract'] == blocked
    binding = report['acceptance']['evidence'][0]['details']['measurement_binding']
    assert binding['artifact_sha256']==before and binding['status']=='bound'
    bad = {**context, 'artifact_sha256s':['0'*64]}
    try:
        validate_geometry_files([{'role':'model','format':'step','path':str(step)}], acceptance=acceptance, measurement_context=bad)
    except ValueError:
        pass
    else:
        raise AssertionError('wrong artifact hash accepted')
    assert hashlib.sha256(step.read_bytes()).hexdigest()==before
    # Topology is a separate obligation: equal diameter/count does not prove
    # that an opening reaches the other side. Reopen each actual FCStd before
    # independently reading its STEP (no native feature flags are consulted).
    program = f'''
import FreeCAD as App, Part
root = {str(root)!r}
plate = Part.makeBox(40, 30, 12)
axis = App.Vector(0, 0, 1)
def bore(z, depth, radius=3, x=20):
    return Part.makeCylinder(radius, depth, App.Vector(x, 15, z), axis)
through = plate.cut(bore(-1, 14))
shapes = {{
    'blind': plate.cut(bore(8, 5)),
    'through': through,
    'counterbore': through.cut(bore(9, 4, 5)),
    'countersink': through.cut(Part.makeCone(3, 5, 2, App.Vector(20, 15, 10))),
    'sealed_cavity': plate.cut(bore(4, 4)),
    'thin_web': plate.cut(bore(.01, 12)),
    'mixed': through.cut(bore(8, 5, x=10)),
}}
# A local through-wall passage opens into a real cavity. The opposite wall
# must remain intact; extending the test ray across the whole part is wrong.
enclosure = Part.makeBox(40, 30, 24).cut(Part.makeBox(34, 24, 21, App.Vector(3, 3, 3)))
side_bore = lambda x, length: Part.makeCylinder(3, length, App.Vector(x, 15, 12), App.Vector(1, 0, 0))
shapes['wall_through'] = enclosure.cut(side_bore(37, 4))
shapes['wall_blind'] = enclosure.cut(side_bore(38, 3))
shapes['wall_thin_web'] = enclosure.cut(side_bore(37.01, 4))
shapes['wall_both_sides'] = enclosure.cut(side_bore(-1, 42))
# A full round shaft between two closed internal chambers has two empty end
# sections but no connection to exterior. It is not a through opening.
chambers = Part.makeBox(8, 8, 8, App.Vector(8, 11, 2)).fuse(Part.makeBox(8, 8, 8, App.Vector(24, 11, 2)))
chambers = chambers.fuse(Part.makeCylinder(3, 16, App.Vector(12, 15, 6), App.Vector(1, 0, 0)))
shapes['sealed_chambers'] = plate.cut(chambers)
rotated = through.copy()
rotated.rotate(App.Vector(), App.Vector(1, 2, 3), 43)
rotated.translate(App.Vector(81, -32, 67))
shapes['rotated_through'] = rotated
for name, shape in shapes.items():
    doc = App.newDocument(name)
    feature = doc.addObject('PartDesign::Body', 'Body').newObject('PartDesign::Feature', 'Plate')
    feature.Shape = shape
    doc.recompute()
    assert shape.isValid() and len(shape.Solids) == 1
    doc.saveAs(root + '/' + name + '.FCStd')
    App.closeDocument(doc.Name)
    reopened = App.openDocument(root + '/' + name + '.FCStd')
    reopened.recompute()
    Part.export([reopened.getObject('Body')], root + '/' + name + '.step')
    App.closeDocument(reopened.Name)
print('NATIVE_THROUGH_CASES_SAVED')
'''
    script.write_text(program)
    result = subprocess.run(['/opt/freecad/bin/FreeCADCmd', '-c',
        f"exec(compile(open({str(script)!r}).read(), {str(script)!r}, 'exec'))"], capture_output=True, text=True)
    assert result.returncode == 0 and 'NATIVE_THROUGH_CASES_SAVED' in result.stdout and 'Traceback' not in result.stdout + result.stderr, result.stdout + result.stderr
    through_evidence = {}
    for name, expected in [('blind', 'failed'), ('through', 'passed'), ('counterbore', 'passed'),
                           ('countersink', 'passed'), ('sealed_cavity', 'failed'), ('thin_web', 'failed'),
                           ('mixed', 'failed'), ('rotated_through', 'passed'),
                           ('wall_through', 'passed'), ('wall_blind', 'failed'),
                           ('wall_thin_web', 'failed'), ('wall_both_sides', 'passed'),
                           ('sealed_chambers', 'failed')]:
        native_path, step_path = root / (name + '.FCStd'), root / (name + '.step')
        hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (native_path, step_path)]
        shape = cq.importers.importStep(str(step_path)).val()
        checks = [{'check_id': 'diameter', 'kind': 'hole_diameter', 'comparison': {'op': 'eq', 'value': 6., 'unit': 'mm'}},
                  {'check_id': 'through', 'kind': 'hole_through', 'comparison': {'op': 'eq', 'value': 1., 'unit': 'count'}}]
        rows = measure_checks(shape, checks, acceptance_version='engineering-acceptance.v2', comparison_policy_id='occt-confusion-v1')
        assert rows[0]['outcome'] == 'passed', (name, rows)
        assert rows[1]['outcome'] == expected, (name, rows)
        assert all(v == 1 for v in rows[1]['measured']) == (expected == 'passed'), (name, rows)
        if name in {'sealed_cavity', 'sealed_chambers'}:
            count = measure_checks(shape, [{'check_id': 'count', 'kind': 'hole_count',
                'comparison': {'op': 'eq', 'value': 1., 'unit': 'count'}}],
                acceptance_version='engineering-acceptance.v2', comparison_policy_id='occt-confusion-v1')[0]
            assert count['outcome'] == 'indeterminate', count
            assert count['details']['hole_inventory']['complete'] is False, count
        if name in {'wall_through', 'wall_both_sides'}:
            count = measure_checks(shape, [{'check_id':'one_side_hole', 'kind':'hole_count',
                'comparison':{'op':'eq','value':1.,'unit':'count'}, 'scope':{'axis':[1,0,0]}}],
                acceptance_version='engineering-acceptance.v2', comparison_policy_id='occt-confusion-v1')[0]
            assert count['outcome'] == ('passed' if name == 'wall_through' else 'failed'), count
        assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in (native_path, step_path)] == hashes
        through_evidence[name] = {'native_sha256': hashes[0], 'step_sha256': hashes[1], 'evidence': rows}
    print('CAD_ACCEPTANCE_COMPARISON_V2=' + json.dumps({'step_sha256': before, 'evidence': evidence,
        'through_evidence': through_evidence, 'v1_retained': True}))


def verify_feature_pattern(shape, pattern):
    check = dict(check_id='measured-local', kind='feature_pattern', scope={}, pattern=pattern,
                 comparison={'op':'eq', 'value':1., 'unit':'count'})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'probe.step'
        cq.exporters.export(shape, str(path))
        reloaded = cq.importers.importStep(str(path)).val()
        assert reloaded.isValid() and len(reloaded.Solids()) == 1
        result, = measure_checks(reloaded, [check], acceptance_version='engineering-acceptance.v2',
                                 comparison_policy_id='occt-confusion-v1')
        assert result['method'] == 'analytic_surface_inventory'
        assert result['outcome'] in ('passed', 'failed'), result
        return result['outcome'] == 'passed'


def check_open_pockets():
    def prism(width, height, depth, bottom):
        return cq.Solid.makeBox(width, height, depth, cq.Vector(-width/2, -height/2, bottom))

    blank = prism(48, 32, 10, 0)
    pocket = blank.cut(prism(18, 9, 5, 5))
    target = dict(feature='pocket', size=[18, 9], depth=5, centered=True)
    assert verify_feature_pattern(pocket, target)
    capped = blank.cut(prism(18, 9, 4, 5))
    for wrong in (capped, capped.cut(prism(3, 3, 2, 8)), pocket.cut(prism(20, 12, 2, 8)),
                  pocket.cut(prism(2, 2, 6, 0)), pocket.cut(prism(4, 34, 2, 6))):
        assert not verify_feature_pattern(wrong, target)
    island = pocket.fuse(prism(4, 2, 3, 5))
    assert not verify_feature_pattern(island, target)
    assert verify_feature_pattern(island, dict(target, island_count=1))
    assert not verify_feature_pattern(pocket, dict(target, island_count=1))
    tilted = pocket.rotate((0, 0, 0), (1, 0, 0), 30).translate((13, -9, 8))
    assert not verify_feature_pattern(tilted, target)
    frame = dict(normal=[0., -.5, 3**.5/2], x_axis=[1., 0., 0.])
    assert verify_feature_pattern(tilted, dict(target, pocket_frame=frame))
    assert not verify_feature_pattern(tilted, dict(target, pocket_frame=frame, size=[9, 18]))


check_open_pockets()


# Other through holes and blind bores survive even if the intended group
# disappears. Export every variant before applying the same frozen predicate.
support = cq.Solid.makeBox(72, 52, 6, cq.Vector(-36, -26, 0))
for y in (-31.5, 31.5):
    support = support.fuse(cq.Solid.makeBox(18, 14, 6, cq.Vector(-9, y-7, 0))).clean()
for x in (-28, 28):
    for y in (-20, 20):
        support = support.cut(cq.Solid.makeCylinder(1.7, 7, cq.Vector(x, y, 0)))
        support = support.cut(cq.Solid.makeCylinder(1.25, 3, cq.Vector(x*0.65, y, 0)))
mounts = dict(feature='bore', count=2, diameter=4.5, through=True, centers=[[0, -31.5], [0, 31.5]])
for fault in ('correct', 'missing', 'one', 'diameter', 'location', 'blind'):
    variant = support
    for x, y in mounts['centers']:
        if fault == 'missing' or (fault == 'one' and y > 0):
            continue
        variant = variant.cut(cq.Solid.makeCylinder(1.25 if fault == 'diameter' else 2.25,
            3 if fault == 'blind' else 7, cq.Vector(3 if fault == 'location' else x, y, 0)))
    assert verify_feature_pattern(variant, mounts) == (fault == 'correct'), fault


plate = cq.Solid.makeBox(54, 42, 6, cq.Vector(-27, -21, 0))
axes = [[-13, 0], [13, 0]]
through = dict(feature='bore', count=2, diameter=4, centers=axes, through=True)
recess = dict(feature='bore', count=1, diameter=8, depth=2, centers=[[0, 0]], through=False)
for fault in ('none', 'missing', 'offset', 'undersized', 'membrane', 'depth', 'puncture'):
    cover = plate.cut(cq.Solid.makeCylinder(2, 8, cq.Vector(-13, 0, -1)))
    if fault != 'missing':
        cover = cover.cut(cq.Solid.makeCylinder(1.9 if fault == 'undersized' else 2,
            6.999 if fault == 'membrane' else 8, cq.Vector(13.1 if fault == 'offset' else 13, 0, -1)))
    z = {'depth': 3.9, 'puncture': -1}.get(fault, 4)
    cover = cover.cut(cq.Solid.makeCylinder(4, 7-z, cq.Vector(0, 0, z)))
    assert verify_feature_pattern(cover, through) == (fault in ('none', 'depth', 'puncture')), fault
    assert verify_feature_pattern(cover, recess) == (fault not in ('depth', 'puncture')), fault

# A counterbored boss has an intermediate horizontal floor. Full-width ribs
# split the level they stand on into disjoint faces.
boss = plate.fuse(cq.Solid.makeCylinder(5, 13, cq.Vector(0, 0, 6)))
boss = boss.cut(cq.Solid.makeCylinder(1.5, 9, cq.Vector(0, 0, 11)))
assert verify_feature_pattern(boss, dict(feature='projection', count=1, depth=13, diameter=10))
ribs = plate
for x in [-15, 0, 15]:
    ribs = ribs.fuse(cq.Solid.makeBox(2, 42, 11, cq.Vector(x-1, -21, 6)))
assert verify_feature_pattern(ribs, dict(feature='projection', count=3, width=2, depth=11))
assert not verify_feature_pattern(ribs, dict(feature='projection', count=4, width=2, depth=11))


def test_cut_profile_and_linework_have_distinct_obligations(tmp_path, defect):
    import ezdxf
    doc = ezdxf.new(units=ezdxf.units.MM)
    entities = doc.modelspace()
    entities.add_lwpolyline([(0, 0), (100, 0), (100, 50), (0, 50)], close=defect != 'open')
    entities.add_circle((20, 25), 3)
    entities.add_circle(({'coincident': 20, 'outside': 99, 'separate': 110, 'intersect': 24}.get(defect, 80), 25), 3)
    path = tmp_path / 'plate.dxf'
    doc.saveas(path)
    def validate(checks, expected):
        return validate_geometry_files([{'role': 'drawing', 'format': 'dxf', 'path': path}],
            expected_dimensions=expected, measurement_context={'drawing_checks': checks})['outcome']
    assert validate([], {'y': 50}) == 'passed'
    assert validate([], {'y': 49}) == 'failed'
    assert validate(['cut_profile'], {'y': 50, 'circle_count': 2}) == (
        'passed' if defect == 'good' else 'failed')


with tempfile.TemporaryDirectory() as folder:
    for defect in ['open', 'coincident', 'outside', 'separate', 'intersect', 'good']:
        test_cut_profile_and_linework_have_distinct_obligations(Path(folder), defect)

assert not verify_feature_pattern(plate.fuse(cq.Solid.makeBox(10, 10, 13, cq.Vector(-5, -5, 6))),
                                  dict(feature='projection', count=1, depth=13, diameter=10))
sleeve = cq.Workplane('XY').circle(15).circle(10).extrude(10).val()
assert not verify_feature_pattern(sleeve, dict(feature='outer_cylinder', diameter=20))
assert verify_feature_pattern(sleeve, dict(feature='outer_cylinder', diameter=30))


with tempfile.TemporaryDirectory() as folder:
    import ezdxf
    path = Path(folder) / 'bounds.dxf'
    def check_drawing(doc, checks, dims, *, svg=False, substitute=False):
        from drawing_svg import render_svg
        doc.saveas(path)
        context = {'drawing_checks': checks}
        if svg:
            rendered, _ = render_svg(ezdxf.readfile(path))
            context['svg_sha256'] = hashlib.sha256(rendered + (b' ' if substitute else b'')).hexdigest()
        return validate_geometry_files([{'role':'drawing','format':'dxf','path':path}],
            expected_dimensions=dims, measurement_context=context)['outcome']

    for defect in ('none', 'shifted', 'trapezoid', 'text'):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        outline = model.add_lwpolyline([(0,0),(45,0),(43 if defect=='trapezoid' else 45,20),(0,20)], close=True)
        if defect == 'shifted':
            outline.translate(2,0,0)
        if defect == 'text':
            model.add_text('label')
        result = check_drawing(doc, ['cut_profile','rectangular_outline','no_annotations'], dict(min_x=0,min_y=0,x=45,y=20))
        assert result == ('passed' if defect == 'none' else 'failed'), (defect, result)
    for endpoint in [(45,0), (42,0), (45,1)]:
        doc = ezdxf.new(units=ezdxf.units.MM)
        doc.modelspace().add_line((-5,0),endpoint)
        actual = check_drawing(doc, ['single_segment'], dict(min_x=-5,min_y=0,max_x=45,max_y=0))
        assert actual == ('passed' if endpoint == (45,0) else 'failed')


    for fault in ('good', 'split', 'arcs', 'extra', 'hidden', 'guide', 'frozen', 'invisible', 'rotated'):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        vertices = [(0,0), (48,0), (48,24), (0,24)]
        if fault == 'split':
            vertices.insert(1, (17,0))
        model.add_lwpolyline(vertices, close=True)
        model.add_circle((10,12), 2)
        if fault != 'arcs':
            model.add_circle((38,12), 2)
        if fault in ('arcs', 'extra'):
            center = (38,12) if fault == 'arcs' else (24,12)
            for a,b in [(0,90),(90,270),(270,360)]:
                model.add_arc(center, 2, a, b)
        if fault in ('guide','hidden','frozen'):
            layer = doc.layers.add('aux')
            layer.freeze() if fault == 'frozen' else layer.off()
            if fault == 'guide':
                model.add_line((-1,12),(50,12),dxfattribs={'layer':'aux'})
            else:
                model.query('CIRCLE')[0].dxf.layer = 'aux'
        if fault == 'invisible':
            model.query('CIRCLE')[1].dxf.invisible = 1
        if fault == 'rotated':
            for entity in model:
                entity.rotate_z(0.3)
        checks = ['cut_profile','rectangular_outline']
        dims = dict(side_long_mm=48, side_short_mm=24, circle_count=2, circle_1_diameter=4, circle_2_diameter=4)
        result = check_drawing(doc, checks, dims)
        assert result == ('passed' if fault in ('good','arcs','split','rotated','guide') else 'failed'), (fault,result)
        assert check_drawing(doc, checks, dims, svg=True) == result, fault
        assert check_drawing(doc, checks, dims, svg=True, substitute=True) == 'failed', fault
        assert check_drawing(doc, checks, dict(dims,side_short_mm=25)) == 'failed', fault


    # Counting circular bores alone must not certify an exact inventory of
    # interior contours. A non-circular cutout may be intentional or spurious.
    doc = ezdxf.new(units=ezdxf.units.MM)
    model = doc.modelspace()
    model.add_lwpolyline([(3, 4), (43, 4), (43, 28), (3, 28)], close=True)
    checks = ['cut_profile', 'rectangular_outline']
    dims = dict(inner_loop_count=0, circle_count=0)
    assert check_drawing(doc, checks, dims, svg=True) == 'passed'
    model.add_lwpolyline([(6, 6), (9, 6), (9, 19), (6, 19)], close=True)
    assert check_drawing(doc, checks, dims, svg=True) == 'failed'
    assert check_drawing(doc, checks, dict(dims, inner_loop_count=1)) == 'passed'
    model.add_circle((32, 15), 2)
    assert check_drawing(doc, checks, dict(inner_loop_count=1, circle_count=1)) == 'failed'
    assert check_drawing(doc, checks, dict(inner_loop_count=2, circle_count=1)) == 'passed'
    assert check_drawing(doc, checks, dict(circle_count=1)) == 'passed'


    for layer in ('0', 'WALLS'):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        model.add_lwpolyline([(0,0),(92,0),(92,48),(0,48)], close=True)
        model.add_circle((59,24), 3, dxfattribs={'layer':layer})
        for purpose in ([], checks):
            assert check_drawing(doc, purpose, dict(circle_count=1, circle_1_x=0)) == 'failed'
            assert check_drawing(doc, purpose, dict(circle_count=1, circle_1_x=13)) == 'passed'

    # DXF defines a zero sweep independently of the OCCT circle factory.
    for start, end, valid in ((0, 0, False), (90, 90, False), (0, 360, True)):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        model.add_lwpolyline([(0,0),(32,0),(32,24),(0,24)], close=True)
        model.add_arc((14, 11), 3, start, end)
        for svg in (False, True):
            observed = check_drawing(doc, checks, dict(circle_count=1), svg=svg)
            assert observed == ('passed' if valid else 'failed'), (start, end, svg, observed)
    model.query('LWPOLYLINE')[0].dxf.const_width = 1
    assert check_drawing(doc, checks, dict(circle_count=1), svg=True) == 'failed'

    # Axis spans come from exact arcs, not the display Beziers.
    for radius, segments, valid in ((80, 1, True), (80, 5, True), (79.9945, 5, False)):
        doc = ezdxf.new(units=ezdxf.units.MM)
        model = doc.modelspace()
        if segments == 1:
            model.add_circle((0,0), radius)
        else:
            for i in range(segments):
                model.add_arc((0,0), radius, 360*i/segments, 360*(i+1)/segments)
        model.add_circle((0,0), 3)
        for svg in (False, True):
            result = check_drawing(doc, ['cut_profile'], dict(y=160, circle_count=1, circle_1_y=0), svg=svg)
            assert result == ('passed' if valid else 'failed'), (radius, segments, svg, result)

    # Measure the physical column before binding any diameters. The close
    # second column is still distinct even inside a dimension tolerance.
    failures = []
    for segments, shift, dx, reverse in [(3, 0, 0, False), (5, -173, 0, True),
                                         (4, 2301, 0.0002, True), (2, 2, -0.0002, False)]:
        for swapped in (False, True):
            doc = ezdxf.new(units=ezdxf.units.MM)
            model = doc.modelspace()
            model.add_lwpolyline([(shift+x,y) for x,y in ((-41,-18), (41,-18), (41,18), (-41,18))], close=True)
            lower, upper = ((4, 3) if swapped else (3, 4))
            rows = [(shift+dx, -9, lower, segments), (shift, 9, upper, 2)]
            for x,y,r,n in (reversed(rows) if reverse else rows):
                for i in range(n):
                    model.add_arc((x, y), r, 360*i/n, 360*(i+1)/n)
            dims = dict(circle_count=2, inner_loop_count=2, circle_1_x=min(0,dx), circle_2_x=max(0,dx),
                        circle_1_diameter=8 if dx>0 else 6, circle_2_diameter=6 if dx>0 else 8)
            for svg in (False, True):
                observed = check_drawing(doc, checks, dims, svg=svg)
                if observed != ('failed' if swapped else 'passed'):
                    failures.append((segments, shift, dx, swapped, svg, observed))

    # Semicircle bulges infer both centres from endpoints. Rotating a
    # diameter may move both estimates together, hiding the error in their spread.
    for dx in (0., 1e-6, -1e-6):
        for swapped in (False, True):
            doc = ezdxf.new(units=ezdxf.units.MM)
            model = doc.modelspace()
            model.add_lwpolyline([(-41,-18),(41,-18),(41,18),(-41,18)], close=True)
            lower, upper = (4, 3) if swapped else (3, 4)
            for x, y, r, phase in ((0, 10, upper, 310), (dx, -10, lower, 315)):
                angles = (math.radians(phase), math.radians(phase) + math.pi)
                vertices = [(x+r*math.cos(t), y+r*math.sin(t), math.tan(math.pi/4)) for t in angles]
                model.add_lwpolyline(vertices, format='xyb', close=True)
            dims = dict(circle_count=2, inner_loop_count=2, circle_1_diameter=8 if dx>0 else 6,
                        circle_2_diameter=6 if dx>0 else 8)
            for svg in (False, True):
                observed = check_drawing(doc, checks, dims, svg=svg)
                if observed != ('failed' if swapped else 'passed'):
                    failures.append(('bulge', dx, swapped, svg, observed))

    # The same physical drawing can describe a vertical column or two
    # independent columns. A permitted offset must not exchange hole IDs.
    for dx in (0.004, 0.009, -0.003):
        for swap in (False, True):
            doc = ezdxf.new(units=ezdxf.units.MM)
            model = doc.modelspace()
            outline = model.add_lwpolyline([(-38,-24),(38,-24),(38,24),(-38,24)], close=True)
            a = model.add_circle((dx, -11), 5 if swap else 3)
            b = model.add_circle((0, 13), 3 if swap else 5)
            targets = dict(circle_count=2, circle_1_diameter=6, circle_2_diameter=10,
                           circle_1_x=0, circle_2_x=0)
            handles = [entity.dxf.handle for entity in (outline, a, b)]
            for order in (handles, handles[::-1], handles[1:]+handles[:1], ['0']):
                model.set_redraw_order(dict(zip(handles, order)))
                for svg in (False, True):
                    for separate in (False, True):
                        dims = dict(targets)
                        if separate:
                            dims.update(circle_1_x=min(dx,0), circle_2_x=max(dx,0))
                        expected = 'passed' if swap == (separate and dx>0) else 'failed'
                        observed = check_drawing(doc, checks, dims, svg=svg)
                        if observed != expected:
                            failures.append(('column', dx, swap, order, svg, separate, observed))

    # Both entity and layer linetypes affect the actual path. Dashed linework
    # remains legitimate when no continuous cutting profile is requested.
    for style in ('continuous', 'layer', 'outline', 'inner', 'background'):
        doc = ezdxf.new(units=ezdxf.units.MM)
        doc.linetypes.add('Interrupted', pattern=[5.0, 3.0, -2.0])
        doc.layers.add('Stock', linetype='Interrupted' if style=='layer' else 'Continuous')
        model = doc.modelspace()
        outline = model.add_lwpolyline([(0,0),(62,0),(62,28),(0,28)], close=True, dxfattribs={'layer':'Stock'})
        hole = model.add_circle((12, 15), 4)
        if style in ('outline', 'inner'):
            (outline if style=='outline' else hole).dxf.linetype = 'Interrupted'
        if style=='background':
            hole.rgb = (33,40,48)
        dims = dict(inner_loop_count=1, circle_count=1)
        observed = check_drawing(doc, checks, dims, svg=True)
        if observed != ('passed' if style=='continuous' else 'failed'):
            failures.append((style, observed))
        if style in ('outline', 'layer'):
            assert check_drawing(doc, [], {'x':62}, svg=True) == 'passed'
        assert check_drawing(doc, checks, dims) == 'passed'
    assert not failures, failures


# Identical analytic walls can have arbitrary STEP seams. A real opening
# destroys the full wall even when arcs still have the requested radius.
for count in (2, 3, 4):
    sector = cq.Solid.makeCylinder(7, 12, angleDegrees=360/count)
    sectors = [sector.rotate((0,0,0), (0,0,1), i*360/count) for i in range(count)]
    split = sectors[0].fuse(*sectors[1:])
    assert sum(f.geomType() == 'CYLINDER' for f in split.Faces()) == count
    tube = split.cut(cq.Solid.makeCylinder(2, 12))
    assert verify_feature_pattern(tube, dict(feature='outer_cylinder', diameter=14))
    assert not verify_feature_pattern(tube, dict(feature='outer_cylinder', diameter=4))
    boss = plate.fuse(split.translate((0, 0, 6)))
    assert verify_feature_pattern(boss, dict(feature='projection', count=1, depth=12, diameter=14))
    notched = tube.cut(cq.Solid.makeBox(6,2,12,cq.Vector(1.5,-1,0)))
    assert not verify_feature_pattern(notched, dict(feature='outer_cylinder', diameter=14))
print("CAD_EXTENDED_CONTOURS_OK")
