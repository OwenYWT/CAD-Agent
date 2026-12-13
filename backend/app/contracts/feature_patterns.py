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


def pattern_matches(pattern, observations, tolerance):
    """All requested properties must hold on the same features."""
    feature = pattern['feature']
    centers = pattern.get('centers') or []
    count = pattern.get('count')
    def matches(field, actual):
        value = pattern.get(field)
        return value is None or abs(actual - value) <= tolerance

    if feature == 'blend':
        found = sum(r['count'] for r in observations if matches('radius', r['radius'])
                    and (not pattern.get('surface') or pattern['surface'] == r['surface']))
        return found == count if count is not None else found > 0
    if feature == 'pocket':
        return any(math.dist(row['size'], pattern['size']) <= tolerance and matches('depth', row['depth'])
                   for row in observations)
    if feature == 'projection':
        return any(row['count'] == count and matches('depth', row['depth'])
                   and _positions(row['centers'], centers, tolerance)
                   and all(matches('diameter', w) and matches('diameter', h) and matches('width', min(w,h))
                           for w,h in row['sizes']) for row in observations)
    if feature != 'bore':
        raise ValueError('unknown feature observation')
    rows = observations
    if centers:
        rows = [r for r in rows if abs(r['axis'][2]-1) <= tolerance
                and any(math.dist(r['center'], point) <= tolerance for point in centers)]
    if pattern.get('pitch_diameter') is not None:
        rows = [r for r in rows if abs(r['axis'][2]-1) <= tolerance
                and matches('pitch_diameter', 2*math.hypot(*r['center']))]
    if not centers and pattern.get('pitch_diameter') is None:
        rows = [r for r in rows if matches('diameter', r['diameter'])
                and (pattern.get('through') is None or r['through'] is pattern['through'])]
    if not rows or (count is not None and len(rows) != count):
        return False
    if not _positions([r['center'] for r in rows], centers, tolerance):
        return False
    if pattern.get('equally_spaced') and len(rows) > 1:
        angles = sorted(math.atan2(y, x) for x, y in (r['center'] for r in rows))
        if any(abs(b-a-math.tau/len(rows))*pattern['pitch_diameter']/2 > tolerance
               for a,b in zip(angles, angles[1:]+[angles[0]+math.tau])):
            return False
    return all(matches('diameter', r['diameter']) and matches('depth', r['depth'])
               and (pattern.get('through') is None or r['through'] is pattern['through']) for r in rows)
