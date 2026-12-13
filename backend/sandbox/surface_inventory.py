"""Analytic features of the exported shape, independent of the generator's claims."""
import math
from collections import defaultdict

from OCP.BRepAdaptor import BRepAdaptor_Surface


def _contains(outer, inner, tolerance):
    return all(abs(a-b) + w/2 <= v/2 + tolerance for a, b, v, w in
               zip(outer['center'], inner['center'], outer['size'], inner['size']))


def surface_inventory(shape, tolerance):
    levels = defaultdict(list)
    footprints = {}
    radii = defaultdict(int)
    for face in shape.Faces():
        kind = face.geomType()
        if kind == 'PLANE' and face.normalAt().z > 1 - 1e-8:
            # The outer boundary, unlike the area centroid, is independent of holes.
            b = face.outerWire().BoundingBox()
            z = round(b.zmin, 7)
            # A full-width rib divides its support into disconnected planar strips.
            footprints[z] = footprints[z].add(b) if z in footprints else b
            levels[z].append(dict(
                center=[(b.xmax+b.xmin)/2, (b.ymax+b.ymin)/2], size=[b.xlen, b.ylen]))
        elif kind in ('TORUS', 'CYLINDER'):
            s = BRepAdaptor_Surface(face.wrapped, True)
            if kind == 'TORUS':
                radii['torus', s.Torus().MinorRadius()] += 1
            elif s.LastUParameter() - s.FirstUParameter() < math.tau - 1e-8:
                radii['cylinder', s.Cylinder().Radius()] += 1
    heights = sorted(levels)
    projections, pockets = [], []
    for i, z in enumerate(heights):
        faces = levels[z]
        # A blind-hole floor is an intermediate Z level, not a support for the
        # surrounding boss. Find the highest lower face spanning the whole group.
        if i:
            top = footprints[z]
            base = next((h for h in reversed(heights[:i])
                         if footprints[h].xmin <= top.xmin+tolerance and footprints[h].xmax >= top.xmax-tolerance
                         and footprints[h].ymin <= top.ymin+tolerance and footprints[h].ymax >= top.ymax-tolerance), None)
            if base is not None:
                projections.append(dict(count=len(faces), depth=z-base, centers=[f['center'] for f in faces],
                                        sizes=[f['size'] for f in faces]))
        for face in faces:
            rim = next((h for h in heights[i+1:] if any(_contains(top, face, tolerance)
                                                        for top in levels[h])), None)
            if rim is not None:
                pockets.append(dict(depth=rim-z, **face))
    return dict(projection=projections, pocket=pockets, blend=[dict(surface=k, radius=r, count=n) for (k, r), n in sorted(radii.items())])


def bore_inventory(shape, passages, tolerance, exterior, through_passage):
    """Use the same material and exterior-connection proof as the full inventory."""
    bores = []
    for hole in passages:
        if not hole['complete']:
            continue
        clear, proof = through_passage(shape, hole, tolerance, exterior)
        ends = proof['end_sections_connected_to_exterior']
        blocked = proof['blocked_end_area_mm2']
        # The planar cap itself borders the exterior void. Test material first.
        open_ends = [connected and not area for connected, area in zip(ends, blocked)]
        closed_end = (sum(open_ends) == 1 and not proof['blocking_solids']
                      and max(blocked) >= math.pi * (hole['diameter']/2 - tolerance)**2)
        bores.append(dict(center=hole['origin'][:2], axis=hole['axis'], diameter=hole['diameter'], depth=hole['depth'],
                          through=True if clear else False if closed_end else None,
                          interval=proof['passage_interval_mm'], blocked_end_area=blocked))
    return bores
