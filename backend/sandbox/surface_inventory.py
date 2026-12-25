"""Analytic features of the exported shape, independent of the generator's claims."""
import math
from collections import defaultdict

import cadquery as cq
from OCP.BRepAdaptor import BRepAdaptor_Surface


def _contains(outer, inner, tolerance):
    return all(abs(a-b) + w/2 <= v/2 + tolerance for a, b, v, w in
               zip(outer['center'], inner['center'], outer['size'], inner['size']))


def _radial_ends(wire, origin, tolerance):
    """Polar angles of the inner and outer end edges of a radial profile."""
    chords = []
    for edge in wire.Edges():
        points = [(v.X-origin[0], v.Y-origin[1]) for v in edge.Vertices()]
        if len(points) != 2 or abs(math.hypot(*points[0])-math.hypot(*points[1])) > tolerance:
            continue
        (x, y), (u, v) = points
        if math.hypot(x+u, y+v) > tolerance:
            chords.append((math.hypot(x, y), math.degrees(math.atan2(y+v, x+u))))
    if len(chords) != 2:
        return None
    (r, a), (s, b) = sorted(chords)
    if s-r > tolerance:
        return dict(root_radius=r, tip_radius=s, start_degrees=a, sweep_degrees=math.remainder(b-a, 360))


def _outer_wall(face, surface, tolerance):
    """Prove a complete vertical wall on the material side, not a bore or a trim."""
    cylinder = surface.Cylinder()
    if abs(cylinder.Axis().Direction().Z()) < 1 - 1e-10:
        return False
    radius = cylinder.Radius()
    start, end = surface.FirstVParameter(), surface.LastVParameter()
    point = surface.Value(surface.FirstUParameter(), (start + end) / 2).Coord()
    radial = cq.Vector(point[0]-cylinder.Location().X(), point[1]-cylinder.Location().Y(), 0)
    return (face.normalAt(cq.Vector(*point)).dot(radial) > 0 and
            abs(face.Area() - math.tau * radius * (end-start)) <= face.outerWire().Length()*tolerance)


def _boss_diameter(wire, walls, height, tolerance):
    rim = wire.Edges()
    if not rim or any(edge.geomType() != 'CIRCLE' for edge in rim):
        return 0.  # A non-circular boundary disproves a cylindrical projection.
    radius = rim[0].radius()
    if abs(wire.Length()-math.tau*radius) > tolerance:
        return 0.
    for wall in walls:
        if (abs(wall.BoundingBox().zlen-height) <= tolerance and
                all(any(edge.isSame(side) for side in wall.Edges()) for edge in rim)):
            return 2*radius
    return None  # Incomplete or split sidewalls cannot certify a cylinder.


def surface_inventory(shape, tolerance, *, radial=False):
    bounds = shape.BoundingBox()
    origin = [(bounds.xmin+bounds.xmax)/2, (bounds.ymin+bounds.ymax)/2]
    levels = defaultdict(list)
    footprints = {}
    radii = defaultdict(int)
    cylinders, walls = [], []
    # Unify adjacent faces on the same analytic support independently in
    # each solid. Disconnected arcs, cuts and internal walls must stay distinct.
    solids = shape.Solids()
    normalized = [solid.clean() for solid in solids]
    if any(not solid.isValid() for solid in normalized):
        raise ValueError("Invalid solid after unifying same-domain faces")
    faces = (face for solid in normalized for face in solid.Faces()) if solids else shape.Faces()
    for face in faces:
        kind = face.geomType()
        if kind == 'PLANE' and face.normalAt().z > 1 - 1e-8:
            # The outer boundary, unlike the area centroid, is independent of holes.
            wire = face.outerWire()
            b = wire.BoundingBox()
            z = round(b.zmin, 7)
            # A full-width rib divides its support into disconnected planar strips.
            footprints[z] = footprints[z].add(b) if z in footprints else b
            levels[z].append(dict(
                wire=wire, center=[(b.xmax+b.xmin)/2, (b.ymax+b.ymin)/2], size=[b.xlen, b.ylen],
                **({'radial': _radial_ends(wire, origin, tolerance)} if radial else {})))
        elif kind in ('TORUS', 'CYLINDER'):
            s = BRepAdaptor_Surface(face.wrapped, True)
            if kind == 'TORUS':
                radii['torus', s.Torus().MinorRadius()] += 1
            elif s.LastUParameter() - s.FirstUParameter() < math.tau - 1e-8:
                radii['cylinder', s.Cylinder().Radius()] += 1
            elif _outer_wall(face, s, tolerance):
                walls.append(face)
                cyl = s.Cylinder()
                if (abs(cyl.Axis().Direction().Z()) > 1-1e-8 and
                        math.dist(cyl.Location().Coord()[:2], origin) <= tolerance):
                    cylinders.append(dict(outward=True, diameter=2*cyl.Radius(), depth=face.BoundingBox().zlen))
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
                projections.append(dict(count=len(faces), depth=z-base, top=z, extent=[bounds.xlen, bounds.ylen],
                                        centers=[f['center'] for f in faces],
                                        cylinder_diameters=[_boss_diameter(f['wire'], walls, z-base, tolerance)
                                                            for f in faces],
                                        sizes=[f['size'] for f in faces], origin=origin, base_thickness=base-bounds.zmin,
                                        **({'radial': [f['radial'] for f in faces]} if radial else {})))
        for face in faces:
            rim = next((h for h in heights[i+1:] if any(_contains(top, face, tolerance)
                                                        for top in levels[h])), None)
            if rim is not None:
                pockets.append(dict(depth=rim-z, origin=origin, center=face['center'], size=face['size']))
    return dict(outer_cylinder=cylinders, projection=projections, pocket=pockets, blend=[dict(surface=k, radius=r, count=n) for (k, r), n in sorted(radii.items())])


def bore_inventory(shape, passages, tolerance, exterior, through_passage, *, projections=None):
    """Use the same material and exterior-connection proof as the full inventory."""
    bounds = shape.BoundingBox()
    origin = [(bounds.xmin+bounds.xmax)/2, (bounds.ymin+bounds.ymax)/2]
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
                          edge_distances=[min(value-low, high-value) for value, low, high in zip(
                              hole['origin'][:2], (bounds.xmin, bounds.ymin), (bounds.xmax, bounds.ymax))],
                          origin=origin, through=True if clear else False if closed_end else None,
                          entrance=('+z' if open_ends[1] else '-z') if closed_end and abs(hole['axis'][2]-1) <= tolerance else None,
                          interval=proof['passage_interval_mm'], blocked_end_area=blocked))
        if projections is not None:
            bores[-1]['on_projection'] = bool(open_ends[1] and abs(hole['axis'][2]-1) <= tolerance and any(
                abs(row['top']-hole['end']) <= tolerance and
                any(math.dist(center, hole['origin'][:2]) <= tolerance for center in row['centers'])
                for row in projections))
    return bores
