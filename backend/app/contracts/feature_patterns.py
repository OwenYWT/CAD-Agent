"""Match source-bound feature groups to complete analytic observations on a STEP."""
import math


def _positions(observed, expected, tolerance):
    if not expected:
        return True
    if len(observed) != len(expected):
        return False
    remaining = list(observed)
    for point in expected:
        closest = min(remaining, key=lambda p: math.dist(point, p))
        if math.dist(point, closest) > tolerance:
            return False
        remaining.remove(closest)
    return True


def _spacing(angles, radius, tolerance):
    ordered = sorted(angles)
    pitch = math.tau/len(ordered)
    return all(abs(b-a-pitch)*radius <= tolerance for a,b in
               zip(ordered, ordered[1:]+[ordered[0]+math.tau]))


def _corners(points, origin, tolerance):
    x, y = origin
    return len({(a > x, b > y) for a, b in points
                if abs(a-x) > tolerance and abs(b-y) > tolerance}) == 4


def _projection_layout(pattern, row, tolerance):
    layout = pattern.get('layout')
    points = row['centers']
    if layout == 'corners':
        if not _corners(points, row['origin'], tolerance):
            return False
        if pattern.get('spacing') is not None:
            if not pattern.get('spacing_axis'):
                return None
            values = [p['xy'.index(pattern['spacing_axis'])] for p in points]
            return abs(max(values)-min(values)-pattern['spacing']) <= tolerance
        return True
    if layout == 'radial':
        ends = row.get('radial')
        if not ends or not all(ends):
            return None
        angles = [math.radians(e['start_degrees']) for e in ends]
        sweep, start = pattern.get('sweep_degrees'), pattern.get('start_degrees')
        if sweep is not None and any(
                abs(math.radians(e['sweep_degrees']-sweep))*e['tip_radius'] > tolerance for e in ends):
            return False
        radius = min(e['root_radius'] for e in ends)
        if start is not None and not any(
                abs(math.remainder(a-math.radians(start), math.tau))*radius <= tolerance for a in angles):
            return False
        return not pattern.get('equally_spaced') or _spacing(angles, radius, tolerance)
    if layout in ('x', 'y'):
        axis = 'xy'.index(layout)
        if pattern.get('full_span') and any(
                abs(size[1-axis]-row['extent'][1-axis]) > tolerance for size in row['sizes']):
            return False
        if any(size[axis] > size[1-axis]+tolerance for size in row['sizes']):
            return False
        positions = sorted(p[axis] for p in points)
        if pattern.get('limits') and not all(abs(a-b) <= tolerance for a,b in
                                             zip((positions[0], positions[-1]), pattern['limits'])):
            return False
        if (pattern.get('equally_spaced') or pattern.get('spacing') is not None) and len(points) > 1:
            pitch = pattern.get('spacing') or (positions[-1]-positions[0])/(len(points)-1)
            return pitch > tolerance and all(abs(b-a-pitch) <= tolerance for a,b in zip(positions, positions[1:]))
    elif (pattern.get('equally_spaced') or pattern.get('spacing') is not None) and len(points) > 1:
        # Without a named axis only a single linear series is measurable here.
        first, *rest, last = sorted(points)
        span = math.dist(first, last)
        if span <= tolerance or any(abs(math.dist(p, first)+math.dist(p, last)-span) > tolerance for p in rest):
            return None
        pitch = pattern.get('spacing') or span/(len(points)-1)
        return all(abs(math.dist(first, p)-i*pitch) <= tolerance for i,p in enumerate([*rest,last], 1))
    return True


def _bore_center(pattern, observation):
    if pattern.get('center_frame') == 'bounds_center':
        return [v - o for v, o in zip(observation['center'], observation['origin'], strict=True)]
    return observation['center']


def select_bores(pattern, observations, tolerance):
    """Select by location first so a wrong diameter at a requested point stays visible."""
    centers = pattern.get('centers')
    pitch = pattern.get('pitch_diameter')
    diameter = pattern.get('diameter')
    through = pattern.get('through')
    rows = observations
    if centers or pattern.get('centered') or pitch is not None:
        rows = [r for r in rows if abs(r['axis'][2]-1) <= tolerance
                and (not pattern.get('centered') or math.dist(r['center'], r['origin']) <= tolerance)
                and (not centers or any(math.dist(_bore_center(pattern, r), point) <= tolerance for point in centers))
                and (pitch is None or abs(2*math.hypot(*_bore_center(pattern, r))-pitch) <= tolerance)]
    else:
        rows = [r for r in rows if (diameter is None or abs(r['diameter']-diameter) <= tolerance)
                and (through is None or r['through'] in (None, through))]
    if pattern.get('layout') == 'corners':
        rows = [r for r in rows if math.dist(r['center'], r['origin']) > tolerance]
    return rows


def pattern_matches(pattern, observations, tolerance):
    """True / false require evidence. None denotes an unresolved measurement."""
    feature = pattern['feature']
    centers = pattern.get('centers') or []
    count = pattern.get('count')

    def matches(field, actual):
        value = pattern.get(field)
        return value is None or abs(actual - value) <= tolerance

    def centered(row):
        return not pattern.get('centered') or math.dist(row['center'], row['origin']) <= tolerance

    if feature == 'outer_cylinder':
        if any(r.get('outward') is not True for r in observations):
            return None
        return any(matches('diameter', r['diameter']) for r in observations)
    if feature == 'blend':
        found = sum(r['count'] for r in observations if matches('radius', r['radius'])
                    and (not pattern.get('surface') or pattern['surface'] == r['surface']))
        return found == count if count is not None else found > 0
    if feature == 'pocket':
        if (len(observations) != 1 or observations[0].get('method') != 'rectangular_pockets.v1'
                or observations[0].get('frame') != pattern.get('pocket_frame')):
            return None
        inventory, = observations
        for row in inventory['pockets']:
            floor, mouth = row['floor'], row['mouth']
            depth = mouth[2] - floor[2]
            center = [(floor[i] + floor[i+3])/2 for i in (0, 1)]
            size = [floor[i+3] - floor[i] for i in (0, 1)]
            if (row['residual_mm3'] == 0 and depth > tolerance and matches('depth', depth)
                    and all(abs(floor[i] - mouth[i]) <= tolerance for i in (0, 1, 3, 4))
                    and math.dist(size, pattern['size']) <= tolerance
                    and len(row['island_heights']) == (pattern.get('island_count') or 0)
                    and all(0 < h <= depth + tolerance for h in row['island_heights'])
                    and (not pattern.get('centered') or math.dist(center, inventory['origin']) <= tolerance)):
                return True
        return False
    if feature == 'projection':
        def verify_projection(row):
            if pattern.get('diameter') is not None:
                diameters = row.get('cylinder_diameters')
                if not diameters or len(diameters) != row['count']:
                    return None
                if any(d is None for d in diameters):
                    return None
                if not all(matches('diameter', d) for d in diameters):
                    return False
            return _projection_layout(pattern, row, tolerance)

        results = [verify_projection(row) for row in observations
                   if row['count'] == count and matches('depth', row['depth'])
                   and matches('base_thickness', row.get('base_thickness'))
                   and _positions(row['centers'], centers, tolerance)
                   and all(matches('diameter', w) and matches('diameter', h) and matches('width', min(w,h))
                           for w,h in row['sizes'])]
        return True if any(results) else None if None in results else False
    if feature != 'bore':
        raise ValueError('unknown feature observation')
    if pattern.get('total_bores') is not None and len(observations) != pattern['total_bores']:
        return False
    rows = select_bores(pattern, observations, tolerance)
    if count == 0:
        rows = [r for r in rows if matches('diameter', r['diameter'])]
        if any(r['through'] is pattern['through'] for r in rows):
            return False
        return None if any(r['through'] is None for r in rows) else True
    if not rows or count is not None and len(rows) < count:
        return False
    if pattern.get('through') is not None and any(r['through'] is None for r in rows):
        return None
    if count is not None and len(rows) != count or not _positions([_bore_center(pattern, r) for r in rows], centers, tolerance):
        return False
    if pattern.get('layout') == 'corners' and not _corners([r['center'] for r in rows], rows[0]['origin'], tolerance):
        return False
    if pattern.get('edge_offset') is not None:
        if any(len(row.get('edge_distances', ())) != 2 for row in rows):
            return None
        if any(abs(row['axis'][2]-1) > tolerance or any(
                not matches('edge_offset', d) for d in row['edge_distances']) for row in rows):
            return False
    if pattern.get('equally_spaced') and len(rows) > 1:
        angles = [math.atan2(*reversed(_bore_center(pattern, r))) for r in rows]
        if not _spacing(angles, pattern['pitch_diameter']/2, tolerance):
            return False
    return all(matches('diameter', r['diameter']) and matches('depth', r['depth'])
               and (not pattern.get('on_projection') or r['on_projection'])
               and (not pattern.get('entrance') or pattern['entrance'] == r['entrance'])
               and (pattern.get('through') is None or r['through'] is pattern['through']) for r in rows)
