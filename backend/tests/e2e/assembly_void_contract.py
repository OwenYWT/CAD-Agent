"""STEP assembly controls for the isolated OCCT image."""
from copy import deepcopy
from itertools import permutations
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import cadquery as cq

from feature_verification import measure_checks


def predicate(kind, expected, **scope):
    return dict(check_id=kind, kind=kind, required=True, scope=dict(frame='world', **scope),
                comparison=dict(op='eq', value=expected, unit='count'))


def measure(shape, *checks):
    return measure_checks(shape, checks, acceptance_version='engineering-acceptance.v2',
                          comparison_policy_id='occt-confusion-v1')


def step(parts):
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / 'components.step'
        cq.exporters.export(cq.Compound.makeCompound(parts), str(path))
        return cq.importers.importStep(str(path)).val()


def test_air_partition():
    case = cq.Solid.makeBox(35, 24, 10).cut(cq.Solid.makeBox(31, 20, 10, cq.Vector(2, 2, 2)))
    seal = cq.Solid.makeBox(35, 24, 1, cq.Vector(0, 0, 10)).cut(
        cq.Solid.makeBox(31, 20, 1, cq.Vector(2, 2, 10)))
    lid = cq.Solid.makeBox(35, 24, 2, cq.Vector(0, 0, 11))
    check = predicate('void_connected', 0, region_min_mm=[-1]*3, region_max_mm=[36, 25, 16],
                      centers_mm=[[15, 13, 5], [15, 13, 14]])
    for cover, connected in [
        (lid, False), (lid.translate((0, 0, .01)), True),
        (lid.cut(cq.Solid.makeCylinder(.1, 2, cq.Vector(6, 7, 11))), True),
        (lid.cut(cq.Solid.makeCylinder(.1, 2, cq.Vector(6, 7, 11.1))), False),
    ]:
        for order in permutations([case, seal, cover]):
            row, = measure(step(order), check)
            assert row['measured'] == [int(connected)], row
            assert row['outcome'] == ('failed' if connected else 'passed'), row
    open_row, = measure(step([case, seal]), check)
    assert open_row['outcome'] == 'failed'
    overlap, = measure(step([case, seal, lid.translate((0, 0, -.1))]), check)
    assert overlap['outcome'] == 'indeterminate' and not overlap['details']['cad_source_repair_allowed']
    assert overlap['details']['error_code'] == 'acceptance_measurement_failed'
    for invalid in ([2, 10, 4], [1, 10, 4], [-1, 10, 4]):
        bad = deepcopy(check)
        bad['scope']['centers_mm'][0] = invalid
        row, = measure(step([case, seal, lid]), bad)
        assert row['outcome'] == 'indeterminate' and not row['details']['cad_source_repair_allowed']
        assert row['details']['error_code'] == 'acceptance_scope_invalid'


def plate():
    blank = cq.Solid.makeBox(34, 24, 5)
    hole = cq.Solid.makeCylinder(1.8, 5, cq.Vector(6, 8, 0))
    return blank.cut(hole), blank


def test_shared_scan():
    selector = dict(component_region={'min_mm': [14, 9, 1], 'max_mm': [16, 11, 2]})
    checks = [predicate('base_mount_hole_count', 1, **selector),
              predicate('hole_through', 1, axis=[0, 0, 1], **selector),
              predicate('hole_count', 1, **selector)]
    part, _ = plate()
    for order in permutations(checks):
        rows = measure(part, *order)
        assert all(row['outcome'] == 'passed' for row in rows), [row['issues'] for row in rows]


def test_assembly_passages():
    part, blank = plate()
    # A rectangular opening on another member must not be counted as a bore or
    # invalidate an independently located shaft.
    frame = cq.Solid.makeBox(22, 24, 2, cq.Vector(12, 0, 5)).cut(
        cq.Solid.makeBox(18, 20, 2, cq.Vector(14, 2, 5)))
    cap = cq.Solid.makeCylinder(3, 1, cq.Vector(6, 8, 5))
    pin = cq.Solid.makeCylinder(.5, 1, cq.Vector(6, 8, 2))
    regional = predicate('hole_through', 1, region_min_mm=[3, 5, -1],
                         region_max_mm=[9, 11, 5.5], axis=[0, 0, 1])
    local = deepcopy(regional)
    local['scope']['component_region'] = {'min_mm': [20, 6, 2], 'max_mm': [21, 7, 3]}
    for parts, outcome in [([part, frame], 'passed'), ([part, frame, cap], 'failed'),
                           ([part, frame, pin], 'failed'),
                           ([part, frame, cap.translate((0, 0, .1))], 'passed')]:
        for order in [parts, parts[::-1]]:
            row, local_row = measure(step(order), regional, local)
            assert row['outcome'] == outcome, (row['issues'], row['measured'])
            assert local_row['outcome'] == 'passed'
    missing, = measure(step([blank, frame]), regional)
    assert missing['outcome'] == 'failed' and missing['details']['feature_count'] == 0
    broad = deepcopy(regional)
    broad['scope']['region_max_mm'] = [34, 24, 14]
    unknown, = measure(step([part, frame]), broad)
    assert unknown['outcome'] == 'indeterminate' and not unknown['details']['cad_source_repair_allowed']
    ambiguous, = measure(step([part, part.translate((0, 0, 7))]), broad)
    assert ambiguous['outcome'] == 'indeterminate' and not ambiguous['details']['cad_source_repair_allowed']


def test_transverse_position_matching():
    # Nearest-first would consume the only possible match of the second center.
    part = cq.Solid.makeBox(30, 12, 4)
    for x in (8, 11):
        part = part.cut(cq.Solid.makeCylinder(.8, 4, cq.Vector(x, 6, 0)))
    spacer = cq.Solid.makeBox(2, 2, 3, cq.Vector(22, 0, 4))
    shape = step([part, spacer])
    for centers in permutations([[9, 6, -5], [7, 6, 12]]):
        check = predicate('hole_position', 0, region_min_mm=[3, 0, -1], region_max_mm=[16, 12, 5],
                          centers_mm=list(centers), axis=[0, 0, -1])
        check['comparison'].update(unit='mm', tolerance_plus=2, tolerance_source_refs=['drawing'])
        tighter = deepcopy(check)
        tighter['comparison']['tolerance_plus'] -= .001
        tighter['check_id'] = 'tighter'
        row, mismatch = measure(shape, check, tighter)
        assert row['outcome'] == 'passed' and sorted(row['measured']) == [1, 2], row['measured']
        assert mismatch['outcome'] == 'failed' and mismatch['measured'] == row['measured']


def test_curved_void_volume_and_incomplete_holes():
    # An equivalent spline opening can be measured as air without claiming
    # that every curved face is an independently recognized round bore.
    part, _ = plate()
    recess = cq.Solid.makeCylinder(3, 3, cq.Vector(24, 13, 2))
    air = predicate('void_connected', 1, region_min_mm=[-4, -4, -4], region_max_mm=[38, 28, 10],
                    centers_mm=[[24, 13, 4], [24, 13, 8]])
    expected = 34 * 24 * 5 - math.pi * (1.8**2 * 5 + 3**2 * 3)
    for tool, outcome in ((recess, 'passed'), (recess.toNURBS(), 'indeterminate')):
        model = step([part.cut(tool)])
        row, holes = measure(model, air, predicate('hole_count', 2))
        assert row['outcome'] == 'passed', row['issues']
        partition = row['details']['void_partition']
        assert abs(partition['material_mm3'] - expected) <= model.Area() * row['details']['numerical_tolerance_mm']
        assert holes['outcome'] == outcome, holes['issues']
        if outcome == 'indeterminate':
            assert holes['details']['error_code'] == 'acceptance_inventory_incomplete'
            assert holes['details']['hole_inventory']['complete'] is False
            assert holes['details']['cad_source_repair_allowed'] is False


def verify_assembly_voids():
    test_air_partition()
    test_shared_scan()
    test_assembly_passages()
    test_transverse_position_matching()
    test_curved_void_volume_and_incomplete_holes()
