"""Deterministic STEP/STL/DXF validation executed only inside the MCAD sandbox."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
from pathlib import Path
from typing import Any, Iterable


def selected_measurement_shapes(native_path, context, final_shape):
    """Read a confirmed native component, then independently prove STEP presence."""
    import os
    import subprocess
    import tempfile
    import cadquery as cq
    from OCP.Precision import Precision
    try:
        from feature_verification import _measurement_common
        from measurement_binding import rigid_transform
    except ModuleNotFoundError:
        from sandbox.feature_verification import _measurement_common
        from app.contracts.measurement_binding import rigid_transform
    if not native_path or context.get('schema_version')!='measurement-context.v2':
        raise ValueError('selected measurements require an authenticated native checkpoint')
    reference=context['native_reference']
    data=Path(native_path).read_bytes()
    if len(data)!=reference['size_bytes'] or hashlib.sha256(data).hexdigest()!=reference['sha256']:
        raise ValueError('native measurement artifact identity differs from the frozen request')
    with tempfile.TemporaryDirectory(prefix='cad-measurement-') as folder:
        directory=Path(folder)
        request=directory/'request.json'
        request.write_text(json.dumps({'input_path':str(native_path),'sha256':reference['sha256'],
            'objects':context['selected_objects']}))
        process=subprocess.run(['/opt/freecad/bin/FreeCADCmd','-c',
            "import sys; sys.path.insert(0,'/opt/cad-agent'); import measurement_source; measurement_source.main()"],
            env={**os.environ,'CAD_MEASUREMENT_REQUEST':str(request)},text=True,capture_output=True,timeout=60)
        if (process.returncode or 'CAD_MEASUREMENT_SOURCE_READONLY=1' not in process.stdout
                or 'Traceback' in process.stdout+process.stderr):
            raise ValueError('native read-only component extraction failed: '+(process.stdout+process.stderr)[-4000:])
        values=json.loads((directory/'components.json').read_text())
        result={}
        for identity,item in values.items():
            if item.get('status')=='missing':
                result[identity]=item
                continue
            rigid_transform(item['frame_transform'])
            shapes={}
            for frame,artifact in item['shapes'].items():
                filename=artifact['filename']
                if Path(filename).name!=filename:
                    raise ValueError('invalid component artifact filename')
                path=directory/filename
                if hashlib.sha256(path.read_bytes()).hexdigest()!=artifact['sha256']:
                    raise ValueError('component artifact identity differs')
                shapes[frame]=cq.Shape.importBrep(str(path))
            world=shapes['world']
            common=_measurement_common(world,final_shape,'selected_object_presence')
            actual=sum(abs(s.Volume()) for s in common.Solids()) if common is not None else 0.
            expected=sum(abs(s.Volume()) for s in world.Solids())
            epsilon=world.Area()*float(Precision.Confusion_s())
            if expected<=0 or abs(actual-expected)>epsilon:
                result[identity]={'status':'unsupported','reason':'selected_component_not_in_final_step'}
                continue
            result[identity]={'status':'bound','local_shape':shapes['local'],
                'proof':{**item,'contained_in_final_step':True,'native_artifact_sha256':reference['sha256'],
                    'presence_volume_mm3':actual,'volume_error_mm3':epsilon}}
    if hashlib.sha256(Path(native_path).read_bytes()).hexdigest()!=reference['sha256']:
        raise ValueError('read-only binding changed the native input')
    return result


_AXIS_GROUPS = (
    ("width", "depth", "height"),
    ("length", "width", "height"),
    ("length", "depth", "height"),
    ("length", "width", "thickness"),
    ("width", "height", "thickness"),
    ("x", "y", "z"),
    ("width", "height"),
    ("length", "width"),
    ("x", "y"),
)


def _bounds(values: Iterable[float]) -> dict[str, float]:
    numbers = tuple(float(item) for item in values)
    if len(numbers) != 6 or not all(math.isfinite(item) for item in numbers):
        raise ValueError("geometry returned invalid bounds")
    return dict(
        zip(("x_min", "x_max", "y_min", "y_max", "z_min", "z_max"), numbers)
    )


def _dimension_error(
    dimensions: tuple[float, ...],
    expected: dict[str, float],
    *, world_axes: bool = False,
) -> float | None:
    normalized = {str(key).strip().lower(): value for key, value in expected.items()}
    if world_axes and normalized and normalized.keys() <= {'x', 'y', 'z'}:
        errors = []
        for axis, value in normalized.items():
            index, target = 'xyz'.index(axis), float(value)
            if index >= len(dimensions) or not math.isfinite(target) or target <= 0:
                return 1.0
            errors.append(abs(dimensions[index] - target) / target)
        return max(errors)
    group = next(
        (group for group in _AXIS_GROUPS if all(key in normalized for key in group)),
        None,
    )
    if group is None:
        return None
    expected_values = sorted(float(normalized[key]) for key in group)
    if len(dimensions) != len(expected_values) or any(
        not math.isfinite(value) or value <= 0 for value in expected_values
    ):
        return 1.0
    return max(
        abs(actual - wanted) / wanted
        for actual, wanted in zip(sorted(dimensions), expected_values)
    )


def _common(path: Path, *, role: str, artifact_format: str) -> dict[str, Any]:
    payload = path.read_bytes()
    return {
        "role": role,
        "filename": path.name,
        "format": artifact_format,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size_bytes": len(payload),
        "parseable": True,
        "valid": False,
        "solid_count": None,
        "face_count": None,
        "is_watertight": None,
        "volume_mm3": None,
        "bounds_mm": None,
        "dimensions_mm": [],
        "max_dimension_error": None,
        "issues": [],
    }


def _validate_step(path: Path, *, role: str) -> dict[str, Any]:
    import cadquery as cq

    result = _common(path, role=role, artifact_format="step")
    model = cq.importers.importStep(str(path))
    shape = model.val()
    solids = tuple(shape.Solids())
    box = shape.BoundingBox()
    dimensions = (float(box.xlen), float(box.ylen), float(box.zlen))
    result.update(
        {
            "valid": bool(shape.isValid() and solids and min(dimensions) > 0),
            "solid_count": len(solids),
            "volume_mm3": max(0.0, sum(float(item.Volume()) for item in solids)),
            "bounds_mm": _bounds(
                (box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax)
            ),
            "dimensions_mm": dimensions,
        }
    )
    if not shape.isValid():
        result["issues"].append("invalid_topology")
    if not solids:
        result["issues"].append("no_solid")
    if min(dimensions) <= 0:
        result["issues"].append("degenerate_bounds")
    return result


def _validate_stl(path: Path, *, role: str, expected_components: int | None = None) -> dict[str, Any]:
    import trimesh

    result = _common(path, role=role, artifact_format="stl")
    try:
        from mesh_normalization import load_normalized_components
    except ModuleNotFoundError:
        from sandbox.mesh_normalization import load_normalized_components
    # Binary/ASCII STL repeats vertices per triangle and FreeCAD may emit
    # duplicate or degenerate triangles at analytic-surface seams. Normalize
    # only numerically identical vertices (1e-8 mm) and invalid duplicate
    # faces; do not fill holes or otherwise heal failed geometry.
    components = load_normalized_components(path)
    mesh = components[0] if len(components) == 1 else trimesh.util.concatenate(components)
    dimensions = tuple(float(item) for item in mesh.bounding_box.extents)
    bounds = mesh.bounding_box.bounds
    valid = bool(
        not mesh.is_empty
        and len(mesh.faces) > 0
        and mesh.is_watertight
        and math.isfinite(float(mesh.volume))
        and abs(float(mesh.volume)) > 0.001
        and min(dimensions) > 0
    )
    result.update(
        {
            "valid": valid,
            "solid_count": len(mesh.split(only_watertight=False)),
            "face_count": len(mesh.faces),
            "is_watertight": bool(mesh.is_watertight),
            "volume_mm3": max(0.0, abs(float(mesh.volume))),
            "bounds_mm": _bounds(
                (
                    bounds[0][0],
                    bounds[1][0],
                    bounds[0][1],
                    bounds[1][1],
                    bounds[0][2],
                    bounds[1][2],
                )
            ),
            "dimensions_mm": dimensions,
        }
    )
    if mesh.is_empty or len(mesh.faces) == 0:
        result["issues"].append("empty_mesh")
    if not mesh.is_watertight:
        result["issues"].append("not_watertight")
    if expected_components is not None and len(components) != expected_components:
        result['valid'] = False
        result['issues'].append('stl_component_identity_mismatch')
    if result["volume_mm3"] <= 0.001:
        result["issues"].append("degenerate_volume")
    if min(dimensions) <= 0:
        result["issues"].append("degenerate_bounds")
    return result


def _divider_positions(geometry, box, thickness):
    """Candidate vertical divider faces in the local X frame of a projection."""
    faces = set()
    for entity in geometry:
        if entity.dxftype() == 'LINE':
            pairs = [(entity.dxf.start, entity.dxf.end)]
        elif entity.dxftype() == 'LWPOLYLINE':
            points = list(entity.vertices_in_wcs())
            pairs = zip(points, points[1:] + (points[:1] if entity.closed else []))
        else:
            continue
        for a, b in pairs:
            x = a.x - box.extmin.x
            if (abs(a.x-b.x) < .01 and abs(a.y-b.y) > .01
                    and .01 < x < box.size.x-.01):
                faces.add(round(x, 3))
    return sorted(x for x in faces if any(abs(y-x-thickness) < .01 for y in faces))


def _check_divider_projections(entities, boxes, expected, issues):
    def dimension(*names):
        return next((expected[key] for name in names for key in (name, name+'_mm')
                     if expected.get(key, 0) > 0), None)

    thickness = dimension('divider_thickness', 'partition_thickness')
    if not thickness or not {'front', 'top'} <= boxes.keys():
        return
    left, right = dimension('left_length'), dimension('right_length')
    wall = dimension('wall_thickness') or 0
    positions = {}
    for view in ('front', 'top'):
        box = boxes[view]
        positions[view] = _divider_positions(
            (e for e in entities if e.dxf.layer.upper() == view.upper()), box, thickness)
        # A named left/right pair describes the same divider in both views.
        # Its annotations cannot stand in for a missing or displaced face.
        if left and right and not any(abs(x-wall-left) < .01 and
                abs(box.size.x-wall-x-thickness-right) < .01 for x in positions[view]):
            issues.append(f"partition_position_mismatch:{view}")
    front, top = positions['front'], positions['top']
    if front and top and (len(front) != len(top) or any(abs(x-y) > .01 for x,y in zip(front, top))):
        issues.append('partition_projection_mismatch:front:top')


def _drawing_views(entities, expected, result):
    """Measure each required view from its own model-space geometry and rendered dimensions."""
    from ezdxf import bbox
    names = [k[:-2] for k in expected if k.endswith('_x') and (
        k in {'front_x','side_x','top_x','site_x'} or k.startswith('floor_'))]
    issues = result["issues"]
    boxes, seen, measurements = {}, set(), []
    for name in names:
        layer = name.upper()
        geometry = [e for e in entities if e.dxf.layer.upper() == layer]
        box = bbox.extents(geometry, fast=False)
        if not box.has_data or min(box.size.x,box.size.y) <= 0:
            issues.append(f"view_missing:{layer}")
            continue
        if any(min(b.extmax.x,box.extmax.x) > max(b.extmin.x,box.extmin.x) and
               min(b.extmax.y,box.extmax.y) > max(b.extmin.y,box.extmin.y) for b in boxes.values()):
            issues.append(f"views_overlap:{layer}")
        boxes[name] = box
        size = (float(box.size.x),float(box.size.y))
        result.setdefault("view_dimensions_mm", {})[layer] = size
        if any(abs(size[i] - expected[name+'_'+axis]) > 0.01 for i,axis in enumerate('xy')):
            issues.append(f"view_dimension_mismatch:{layer}:{size}")
        signature = tuple(sorted((e.dxftype(), *(round(v,4) for v in
            (b.extmin.x-box.extmin.x,b.extmin.y-box.extmin.y,b.extmax.x-box.extmin.x,b.extmax.y-box.extmin.y)))
            for e in geometry if (b:=bbox.extents([e])).has_data))
        if name.startswith('floor_') and signature in seen:
            issues.append(f"duplicate_floor_geometry:{layer}")
        seen.add(signature)
        # Only measure spans whose extension lines land on actual geometry.
        coordinates = [set(), set()]
        for entity in geometry:
            if entity.dxftype() == 'LINE':
                points = [entity.dxf.start, entity.dxf.end]
            elif entity.dxftype() == 'LWPOLYLINE':
                points = entity.vertices_in_wcs()
            else:
                continue
            for point in points:
                for i in (0,1):
                    coordinates[i].add(round(point[i], 3))
        annotated = set()
        for dim in entities:
            if dim.dxftype()!='DIMENSION' or dim.dxf.layer.upper() != layer+'_DIMENSIONS':
                continue
            if dim.dimtype not in (0,1) or not dim.get_geometry_block() or dim.dxf.text not in ('','<>'):
                continue
            a, b = dim.dxf.defpoint2, dim.dxf.defpoint3
            if not all(box.extmin.x-.01<=p.x<=box.extmax.x+.01 and box.extmin.y-.01<=p.y<=box.extmax.y+.01
                       for p in (a,b)):
                continue
            measured = abs(dim.get_measurement())
            for i in (0,1):
                if abs(abs(a[i]-b[i])-measured) > .01 or not all(
                        round(pt[i],3) in coordinates[i] for pt in (a,b)):
                    continue
                if abs(measured-size[i]) < .01:
                    annotated.add(i)
                elif measured > 0:
                    measurements.append(measured)
        if len(annotated) != 2:
            issues.append(f"view_dimensions_missing:{layer}")
    _check_divider_projections(entities, boxes, expected, issues)
    if 'front' in boxes:
        for name,axis in (('top',0),('side',1)):
            if name in boxes and abs(boxes['front'].center[axis]-boxes[name].center[axis]) > .01:
                issues.append(f"projection_misaligned:{name}")
        for key,value in expected.items():
            if (key.removesuffix('_mm').endswith(('divider_thickness','partition_thickness','left_length','right_length','cell_width'))
                    or key.startswith('compartment_')) and not any(abs(value-v)<.01 for v in measurements):
                issues.append(f"partition_dimension_missing:{key}={value:g}mm")


def _check_openings(entities, walls, box, expected, issues):
    """A thick wall endpoint may be offset from the hinge by half its stroke width."""
    from ezdxf import bbox
    thickness = expected.get('wall_thickness_mm') or expected.get('wall_thickness')
    segments = [e for e in walls if e.dxftype()=='LWPOLYLINE']
    if thickness:
        # Width belongs to each wall segment. A matching exterior wall cannot
        # certify an interior partition. A closed strip can also encode a wall.
        verified = 0
        for entity in segments:
            constant = entity.dxf.get('const_width', 0)
            vertices = list(entity.get_points('se'))
            edges = vertices if entity.closed else vertices[:-1]
            if constant:
                widths = [constant]
            elif any(start or end for start, end in edges):
                widths = [width for pair in edges for width in pair]
            elif entity.closed and len(vertices) == 4:
                bounds = bbox.extents([entity])
                widths = [min(bounds.size.x, bounds.size.y)] if bounds.has_data else []
            else:
                widths = []
            if widths and all(abs(w-thickness) < .01 for w in widths):
                verified += 1
            elif widths:
                issues.append(f"wall_thickness_mismatch:{entity.dxf.handle}:expected={thickness:g}mm")
            else:
                issues.append(f"wall_thickness_unverified:{entity.dxf.handle}")
        if not verified or any(e.dxftype() == 'LINE' for e in walls):
            issues.append(f"wall_thickness_unverified:{thickness:g}mm")
    ends = [point for e in segments if not e.closed and len(e) for point in (e[0],e[-1])]
    ends += [pt for e in walls if e.dxftype() == 'LINE' for pt in (e.dxf.start,e.dxf.end)]
    for entity in entities:
        layer = entity.dxf.layer.upper()
        if layer not in ('HOLES','DOORS','WINDOWS','门','窗','门窗'):
            continue
        bound = bbox.extents([entity])
        if not bound.has_data:
            continue
        overflow = max(0, box.extmin.x-bound.extmin.x, bound.extmax.x-box.extmax.x,
                       box.extmin.y-bound.extmin.y, bound.extmax.y-box.extmax.y)
        if entity.dxftype() != 'ARC':
            if overflow > .01:
                issues.append(f"outside_wall:{layer} {entity.dxftype()} {entity.dxf.handle} overflow={overflow:g}mm")
            continue
        arc = entity.dxf
        sweep = (arc.end_angle-arc.start_angle) % 360
        def near_jamb(pt):
            return any(math.hypot(x-pt.x,y-pt.y) <= (thickness or 0)*.5+.01 for x,y,*_ in ends)
        misaligned = not near_jamb(arc.center) or (
            not any(near_jamb(pt) for pt in (entity.start_point,entity.end_point)))
        if sweep > 180 or sweep <= 0 or misaligned or overflow > .01:
            issues.append(f"door_swing:{layer} ARC {arc.handle} center=({arc.center.x:g},{arc.center.y:g}) "
                          f"radius={arc.radius:g}mm sweep={sweep:g}deg overflow={overflow:g}mm "
                          f"wall=({box.extmin.x:g},{box.extmin.y:g})..({box.extmax.x:g},{box.extmax.y:g}) "
                          f"jamb_mismatch={bool(misaligned)}")


def _check_floor_annotations(entities, box, expected, required, issues):
    """Verify actual symbols and dimension spans. Text alone is not dimensional evidence."""
    import re
    labels = [(e.plain_text().strip(), e.dxf.insert) for e in entities if e.dxftype() in ('TEXT','MTEXT')]
    if 'room_labels' in required and not any(
            box.inside((pos.x,pos.y,0)) and re.search(r'[^\W\d_]{2,}', label) and '平面图' not in label
            for label,pos in labels):
        issues.append('room_labels_missing')
    openings = [e for e in entities if e.dxf.layer.upper() in ('HOLES','DOORS','WINDOWS','门','窗','门窗')]
    if 'door' in required and not any(e.dxftype() == 'ARC' and
            abs(e.dxf.radius-expected.get('door_width_mm',expected.get('door_width',e.dxf.radius))) < .01 for e in openings):
        issues.append('door_swing_missing_or_wrong_width')
    if 'window' in required:
        depth = expected.get('wall_thickness_mm') or expected.get('wall_thickness')
        def window_line(e):
            if e.dxftype() != 'LINE':
                return False
            a,b = e.dxf.start,e.dxf.end
            width = expected.get('window_width_mm',expected.get('window_width'))
            if width and abs(a.distance(b)-width) > .01:
                return False
            return any(abs(a[i]-b[i]) < .01 and (
                min(abs(a[i]-box.extmin[i]),abs(a[i]-box.extmax[i])) <= (depth or .01)) for i in (0,1))
        if not any(window_line(e) for e in openings):
            issues.append('window_missing_or_wrong_width')
    if 'dimensions' not in required:
        return
    for i in (0,1):
        def spans(a,b):
            low,high = sorted((a[i],b[i]))
            return abs(low-box.extmin[i]) < .01 and abs(high-box.extmax[i]) < .01
        rendered = any(e.dxftype() == 'DIMENSION' and e.dimtype in (0,1) and e.get_geometry_block()
                       and e.dxf.text in ('','<>') and spans(e.dxf.defpoint2,e.dxf.defpoint3)
                       and abs(abs(e.get_measurement())-box.size[i]) < .01 for e in entities)
        drafted = any(e.dxftype() == 'LINE' and e.dxf.layer.upper() in ('DIMENSIONS','标注')
                      and spans(e.dxf.start,e.dxf.end) for e in entities) and any(
            re.fullmatch(r'\d+(?:\.\d+)?', t) and abs(float(t)*expected.get('dimension_unit_mm',1)-box.size[i]) < .01
            for t,_ in labels)
        if not rendered and not drafted:
            issues.append(f"overall_dimension_missing:{'xy'[i]}={box.size[i]:g}mm")


def _ordered_holes(loops, tolerance):
    # Use the original analytic arcs before same-domain simplification.
    # Unification can replace even identical centres with a fitted one.
    circles = []
    for loop in loops:
        arcs = loop.Edges()
        if not arcs or any(edge.geomType() != "CIRCLE" for edge in arcs):
            continue
        centres = [edge.arcCenter() for edge in arcs]
        radii = [edge.radius() for edge in arcs]
        if (max(radii) - min(radii) > tolerance
                or any((c - centres[0]).Length > tolerance for c in centres)
                or abs(loop.Length() - math.tau * radii[0]) > tolerance):
            continue
        x = math.fsum(c.x for c in centres) / len(arcs)
        y = math.fsum(c.y for c in centres) / len(arcs)
        radius = math.fsum(radii) / len(arcs)
        circles.append((x, y, 2 * radius))

    # A bulge infers its centre from both vertices. Even all arcs of one
    # hole can share the same roundoff. Use the kernel's point coincidence
    # tolerance, just as for centres within a loop. Bound the whole column
    # from its leftmost centre to prevent chaining. Keep raw measurements.
    ordered = []
    column = []
    for hole in sorted(circles, key=lambda row: row[0]):
        if column and hole[0] - column[0][0] > tolerance:
            ordered.extend(sorted(column, key=lambda row: row[1]))
            column = []
        column.append(hole)
    return ordered + sorted(column, key=lambda hole: hole[1])


def _cut_profile_issue(geometry, measurements, bounds, *, rectangular=False):
    """Validate one planar cutting region from the actual DXF edges, without closing gaps."""
    import cadquery as cq
    from OCP.Precision import Precision
    from ezdxf.math import arc_angle_span_deg

    tolerance = Precision.Confusion_s()
    edges, circles = [], []
    elevation = None
    for entity in geometry:
        parts = entity.virtual_entities() if entity.dxftype() in ('LWPOLYLINE', 'POLYLINE') else (entity,)
        for item in parts:
            kind = item.dxftype()
            if kind == 'LINE':
                a, b = item.dxf.start, item.dxf.end
                if abs(a.z-b.z) > tolerance or a.distance(b) <= tolerance:
                    return 'invalid_cut_segment'
                z = a.z
                edge = cq.Edge.makeLine(tuple(a), tuple(b))
            elif kind in ('ARC', 'CIRCLE') and abs(item.dxf.extrusion.z) == 1:
                center = item.ocs().to_wcs(item.dxf.center)
                z = center.z
                if item.dxf.radius <= tolerance:
                    return 'invalid_cut_radius'
                angles = (item.dxf.start_angle, item.dxf.end_angle) if kind == 'ARC' else (0., 360.)
                if not arc_angle_span_deg(*angles):
                    return 'empty_cut_arc'
                edge = cq.Edge.makeCircle(item.dxf.radius, tuple(center), tuple(item.dxf.extrusion), *angles)
            else:
                raise ValueError(f'unsupported cut entity: {kind}')
            if elevation is not None and abs(z-elevation) > tolerance:
                return 'nonplanar_cut_profile'
            elevation = z
            if kind == 'CIRCLE':
                circles.append(cq.Wire.assembleEdges([edge]))
            else:
                edges.append(edge)
    wires = (cq.Wire.combine(edges, tol=tolerance) if edges else []) + circles
    if not wires or any(not wire.IsClosed() or not wire.isValid() for wire in wires):
        return 'open_or_invalid_cut_contour'
    if sum(len(w.Edges()) for w in wires) != len(edges) + len(circles):
        return 'duplicate_cut_edges'
    # The outer loop must actually enclose each disjoint inner loop. OCCT
    # checks wire self-intersection, orientation and nesting on the plane.
    loops = sorted(wires, key=lambda w: cq.Face.makeFromWires(w).Area(), reverse=True)
    if any(a.distance(b) <= tolerance for i, a in enumerate(loops) for b in loops[i+1:]):
        return 'intersecting_cut_contours'
    # makeFromWires may return a valid compound with multiple islands.
    # Once boundary intersections are excluded one point identifies which
    # side of the outer loop the entire inner wire lies on.
    outer = cq.Face.makeFromWires(loops[0])
    if not outer.isValid() or any(outer.distance(w.Vertices()[0]) > tolerance for w in loops[1:]):
        return 'outside_cut_contour'
    face = cq.Face.makeFromWires(loops[0], loops[1:])
    if not face.isValid() or face.Area() <= tolerance**2 or len(face.Wires()) != len(loops):
        return 'invalid_cut_region'
    # Fuse only tangent segments on the same underlying line or circle.
    # Test validity and nesting before simplification, never heal an open profile.
    planar = face.clean()
    if not planar.isValid() or len(planar.Wires()) != len(loops):
        return 'invalid_cut_region'
    boundary = planar.outerWire()
    if rectangular:
        sides = boundary.Edges()
        if len(sides) != 4 or any(edge.geomType() != 'LINE' for edge in sides):
            return 'not_rectangular_outline'
        for vertex in boundary.Vertices():
            adjacent = [edge for edge in sides if any(v.isSame(vertex) for v in edge.Vertices())]
            if len(adjacent) != 2 or abs(adjacent[0].tangentAt().dot(adjacent[1].tangentAt())) > Precision.Angular_s():
                return 'not_rectangular_outline'
        lengths = sorted(edge.Length() for edge in sides)
        measurements.update(side_short_mm=lengths[0], side_long_mm=lengths[-1])
    if __package__:
        from app.contracts.geometry_request import CUT_PROFILE_VERSION
    else:
        from geometry_request import CUT_PROFILE_VERSION
    # DXF display bounds can be extrema of a cubic approximation. Measure
    # the original analytic outer wire in the same frame as the holes.
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    extents = Bnd_Box()
    BRepBndLib.AddOptimal_s(loops[0].wrapped, extents, False, False)
    limits = extents.Get()
    bounds.extend((limits[:3], limits[3:]))
    measurements.update(profile_version=CUT_PROFILE_VERSION, inner_loop_count=len(loops)-1,
                        holes=_ordered_holes(loops[1:], tolerance))
    return None


def _validate_dxf(path: Path, *, role: str, expected: dict[str,float], required=(), svg_sha256=None) -> dict[str, Any]:
    import ezdxf
    from ezdxf import bbox

    result = _common(path, role=role, artifact_format="dxf")
    document = ezdxf.readfile(path)
    if document.units != ezdxf.units.MM:
        result["issues"].append(f"dxf_units_not_millimetres:{document.units}")
        return result
    if __package__:
        from .drawing_svg import check_svg_contours, render_svg, visible_entities
    else:
        from drawing_svg import check_svg_contours, render_svg, visible_entities
    cut = 'cut_profile' in required
    entities = visible_entities(document) if cut or svg_sha256 else tuple(document.modelspace())
    if svg_sha256:
        rendered, handles = render_svg(document)
        result["svg_sha256"] = hashlib.sha256(rendered).hexdigest()
        if result["svg_sha256"] != svg_sha256:
            result["issues"].append("svg_output_mismatch")
    sheet = bbox.extents(entities, fast=False)
    if not sheet.has_data:
        result["issues"].append("empty_profile")
        return result
    result["drawing_dimensions_mm"] = (float(sheet.size.x),float(sheet.size.y))
    geometry = [e for e in entities if e.dxftype() not in ('TEXT','MTEXT','DIMENSION','LEADER','MULTILEADER')
                and (cut or e.dxf.layer.upper() not in ('DIMENSIONS','ANNOTATIONS','标注'))]
    if svg_sha256 and any(e.dxf.handle not in handles for e in geometry):
        result['issues'].append('svg_geometry_not_visible')
    walls = [e for e in geometry if e.dxf.layer.upper() in ('OUTLINE','WALL','WALLS','墙体')]
    required = set(required)
    if 'no_annotations' in required and len(entities) != len(geometry):
        result['issues'].append('unexpected_annotation_entities')
    linear = 'single_segment' in required
    if linear:
        segments = [part for e in geometry for part in (
            e.virtual_entities() if e.dxftype() in ('LWPOLYLINE', 'POLYLINE') else (e,))]
        if (len(segments) != 1 or segments[0].dxftype() != 'LINE'
                or segments[0].dxf.start.z != segments[0].dxf.end.z
                or segments[0].dxf.start == segments[0].dxf.end):
            result['issues'].append('single_straight_segment_required')
    required -= {'single_segment', 'no_annotations'}
    measurements = {}
    if cut:
        from ezdxf.math import BoundingBox
        contour_bounds = BoundingBox()
        issue = _cut_profile_issue(geometry, measurements, contour_bounds, rectangular='rectangular_outline' in required)
        if issue:
            result['issues'].append(issue)
        else:
            result['cut_measurements'] = measurements
            if svg_sha256:
                issue = check_svg_contours(rendered, geometry, measurements['inner_loop_count'] + 1)
                if issue:
                    result['issues'].append(issue)
                else:
                    measurements['svg_contours'] = measurements['inner_loop_count'] + 1
        required -= {'cut_profile', 'rectangular_outline'}
    if required - {'door', 'window', 'room_labels', 'dimensions'}:
        raise ValueError('unsupported drawing checks')
    # Layer names identify walls only for a requested architectural check.
    # They cannot change the reference origin of a part drawing.
    building = not cut and bool(walls and (required or any(k in expected for k in (
        'wall_thickness', 'wall_thickness_mm', 'envelope_depth_mm', 'overall_depth', 'overall_depth_mm'))))
    box = contour_bounds if cut and 'cut_measurements' in result else bbox.extents(
        walls if building else geometry, fast=False)
    if not box.has_data:
        result["issues"].append("empty_profile")
        return result
    for label, corner in (('min', box.extmin), ('max', box.extmax)):
        for axis, value in (('x', corner.x), ('y', corner.y)):
            key = f'{label}_{axis}'
            if key in expected and abs(value - expected[key]) > .01:
                result['issues'].append(f'coordinate_mismatch:{key}={value:g}mm')
    if not building and not any(k in ('front_x','site_x') or k.startswith('floor_') and k.endswith('_x')
                                for k in expected) and ('wall_thickness_mm' in expected or
            'wall_thickness' in expected and 'x' in expected):
        result['issues'].append("wall_geometry_missing")
    if required:
        _check_floor_annotations(entities,box,expected,required,result['issues'])
    if building:
        _check_openings(geometry,walls,box,expected,result['issues'])
    bounds = _bounds((box.extmin.x, box.extmax.x, box.extmin.y, box.extmax.y, 0, 0))
    if __package__:
        from app.contracts.geometry_request import contour_dimension_issues
    else:
        from geometry_request import contour_dimension_issues
    if not cut and 'circle_count' in expected:
        # Ordinary linework counts individual CIRCLE entities only.
        measurements['holes'] = sorted(
            (center.x, center.y, 2 * float(e.dxf.radius)) for e in geometry
            if e.dxftype() == 'CIRCLE' and abs(e.dxf.extrusion.z) == 1
            for center in (e.ocs().to_wcs(e.dxf.center),)
        )
    result['issues'].extend(contour_dimension_issues(measurements, expected, bounds))
    dims = [e for e in entities if e.dxftype() == 'DIMENSION']
    _drawing_views(geometry+dims, expected, result)
    denominator = expected.get('scale_denominator',1)
    if denominator != 1:
        def covers(v):
            vp = v.dxf
            return (vp.get('id',1)>1 and vp.get('view_height',0)>0 and vp.get('status',1)>0 and
                    abs(vp.height*denominator-vp.view_height)<.01 and all(
                        abs(p[i]-vp.view_center_point[i]) <= span*denominator/2+.01
                        for p in (box.extmin,box.extmax) for i,span in enumerate((vp.width,vp.height))))
        if not any(covers(v) for layout in document.layouts if not layout.is_modelspace for v in layout.query('VIEWPORT')):
            result['issues'].append(f"plot_scale_missing:1:{denominator:g}")
    if ('dimension_unit_mm' in expected and not dims) or any(
            abs(d.override().get('dimlfac',1)*expected.get('dimension_unit_mm',1)-1)>.0001 for d in dims):
        result['issues'].append('dimension_unit_mismatch')
    dimensions = (float(box.size.x),float(box.size.y))
    if not result.get('view_dimensions_mm'):
        for axis,actual in zip('xy',dimensions):
            if axis in expected and abs(actual-expected[axis]) > .01:
                result['issues'].append(f"axis_mismatch:{axis}={actual:g}mm expected={expected[axis]:g}mm")
    if (max(dimensions) if linear else min(dimensions)) <= 0:
        result["issues"].append("degenerate_bounds")
    result.update(valid=not result['issues'], face_count=len(geometry), dimensions_mm=dimensions,
                  bounds_mm=bounds)
    return result


def _acceptance_issue_strings(
    acceptance: dict[str, Any], evidence: list[dict[str, Any]]
) -> list[str]:
    """Expose required acceptance measurement causes in the durable issue list.

    Acceptance rows intentionally remain ``indeterminate`` when the measurement
    kernel cannot prove a predicate.  The old report only retained that status,
    which made source repair blind to the actual cause (for example an oblique
    planar boundary in a rectangular assembly).  Keep the status strict while
    carrying the row's diagnostic issues into the repair-facing report.
    """
    by_id = {
        row.get("check_id"): row
        for row in evidence
        if isinstance(row, dict) and row.get("check_id")
    }
    result: list[str] = []
    for check in acceptance.get("checks") or ():
        if not isinstance(check, dict) or not check.get("required", True):
            continue
        check_id = check.get("check_id")
        row = by_id.get(check_id)
        if not row or row.get("outcome") == "passed":
            continue
        row_issues = [str(item) for item in row.get("issues") or () if str(item)]
        if row_issues:
            result.extend(f"acceptance:{check_id}:{item}" for item in row_issues)
        else:
            result.append(f"acceptance:{check_id}:{row.get('outcome', 'indeterminate')}")
    return list(dict.fromkeys(result))


def validate_geometry_files(
    artifacts: list[dict[str, str]],
    *,
    expected_dimensions: dict[str, float] | None = None,
    dimension_tolerance: float = 0.05,
    expected_solid_count: int | None = None,
    acceptance: dict[str, Any] | None = None,
    measurement_context: dict[str, Any] | None = None,
    native_path: str | None = None,
    baseline_path: Path | None = None,
) -> dict[str, Any]:
    if expected_solid_count is not None and (
        type(expected_solid_count) is not int or expected_solid_count < 1
    ):
        raise ValueError("expected_solid_count must be a positive integer")
    expected = dict(expected_dimensions or {})
    try:
        from geometry_request import is_body_lid_stl, is_fused_assembly_preview
    except ModuleNotFoundError:
        from app.contracts.geometry_request import is_body_lid_stl, is_fused_assembly_preview
    reports: list[dict[str, Any]] = []
    supported = {"step": _validate_step, "stl": _validate_stl, "dxf": _validate_dxf}
    for item in artifacts:
        role = str(item["role"])
        artifact_format = str(item["format"]).lower()
        path = Path(item["path"])
        try:
            if ((measurement_context or {}).get('modeling_backend') == 'freecad'
                    and is_body_lid_stl(artifact_format, expected_solid_count, acceptance)):
                report = _validate_stl(path, role=role, expected_components=expected_solid_count)
            elif artifact_format == 'dxf':
                report = _validate_dxf(path, role=role, expected=expected,
                                       required=(measurement_context or {}).get('drawing_checks', ()),
                                       svg_sha256=(measurement_context or {}).get('svg_sha256'))
            else:
                report = supported[artifact_format](path, role=role)
            if artifact_format == 'dxf' and report.get('view_dimensions_mm'):
                error = None  # Each view has its own target, not the enclosing drawing sheet.
            elif artifact_format == 'dxf' and ('x' in expected or 'y' in expected):
                error = _dimension_error(tuple(report['dimensions_mm']),
                    {axis: expected[axis] for axis in 'xy' if axis in expected}, world_axes=True)
            else:
                error = _dimension_error(tuple(report['dimensions_mm']), expected,
                    world_axes=(acceptance or {}).get('schema_version') == 'engineering-acceptance.v2')
            report["max_dimension_error"] = error
            if error is not None and error > dimension_tolerance:
                report["valid"] = False
                report["issues"].append("dimension_mismatch")
        except Exception as exc:
            report = _common(path, role=role, artifact_format=artifact_format)
            report["parseable"] = False
            report["issues"].append(f"parse_failed:{type(exc).__name__}")
        reports.append(report)
    steps = [item for item in artifacts if item['format'].lower() == 'step']
    step_reports = [item for item in reports if item['format'] == 'step']
    step = step_reports[0] if len(step_reports) == 1 and step_reports[0]['valid'] else None
    if expected_solid_count is not None:
        try:
            from mesh_normalization import export_fused_step_preview
        except ModuleNotFoundError:
            from sandbox.mesh_normalization import export_fused_step_preview
        for report in reports:
            if report['format'] not in {'step', 'stl'}:
                continue
            if step and report['valid'] and is_fused_assembly_preview(
                report['format'], expected_solid_count,
                step['solid_count'], acceptance, measurement_context,
            ):
                # Verify the entire preview, including cuts and component placements.
                try:
                    with tempfile.TemporaryDirectory() as directory:
                        preview = Path(directory) / 'preview.stl'
                        export_fused_step_preview(steps[0]['path'], preview)
                        with preview.open('rb') as stream:
                            regenerated = hashlib.file_digest(stream, 'sha256').hexdigest()
                    if regenerated == report['sha256']:
                        report['regenerated_preview'] = [step['sha256'], regenerated]
                        continue
                except (OSError, RuntimeError, ValueError) as exc:
                    report['issues'].append(f'preview_rebuild_failed:{type(exc).__name__}')
                report['issues'].append('assembly_preview_mismatch')
            elif report['solid_count'] == expected_solid_count:
                continue
            else:
                report['issues'].append('solid_count_mismatch')
            report['valid'] = False
    issues = [f"{report['role']}:{issue}" for report in reports for issue in report['issues']]
    outcome = (
        "indeterminate"
        if any(not item["parseable"] for item in reports)
        else "passed"
        if reports and all(item["valid"] for item in reports)
        else "failed"
    )
    result = {
        "schema_version": "durable-geometry-report.v1",
        "outcome": outcome,
        "artifact_kind": "profile"
        if reports and all(item["format"] == "dxf" for item in reports)
        else "solid",
        "expected_dimensions_mm": expected,
        "dimension_tolerance": dimension_tolerance,
        "artifacts": reports,
        "issues": issues,
    }
    if (measurement_context or {}).get('drawing_checks'):
        result['drawing_checks'] = measurement_context['drawing_checks']
    if acceptance is not None or expected_solid_count is not None or (measurement_context or {}).get('drawing_checks') or (measurement_context or {}).get('svg_sha256'):
        try:
            from geometry_request import geometry_request_digest
        except ModuleNotFoundError:
            from app.contracts.geometry_request import geometry_request_digest
        result['request_sha256'] = geometry_request_digest(
            expected_dimensions_mm=expected, dimension_tolerance=dimension_tolerance,
            expected_solid_count=expected_solid_count, acceptance=acceptance, measurement_context=measurement_context)
    if acceptance is not None:
        try:
            from feature_verification import measure_checks
        except ModuleNotFoundError:
            from sandbox.feature_verification import measure_checks
        evidence = []
        digest = hashlib.sha256(json.dumps(acceptance, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        if len(steps) == 1 and all(item['parseable'] for item in reports):
            import cadquery as cq
            shape = cq.importers.importStep(steps[0]['path']).val()
            bound_shapes=None
            baseline_shape=None
            if baseline_path is not None:
                baseline = measurement_context['baseline_step']
                if (baseline_path.stat().st_size != baseline['size_bytes']
                        or hashlib.sha256(baseline_path.read_bytes()).hexdigest() != baseline['sha256']):
                    raise ValueError('base STEP differs from the bound revision')
                baseline_shape = cq.importers.importStep(str(baseline_path)).val()
            if (measurement_context or {}).get('selected_objects'):
                bound_shapes=selected_measurement_shapes(native_path,measurement_context,shape)
            evidence = measure_checks(shape, acceptance['checks'],
                acceptance_version=acceptance.get('schema_version', 'engineering-acceptance.v1'),
                comparison_policy_id=acceptance.get('comparison_policy_id'), binding_context=measurement_context,
                acceptance_digest=digest, artifact_sha256=hashlib.sha256(Path(steps[0]['path']).read_bytes()).hexdigest(),
                bound_shapes=bound_shapes, baseline_shape=baseline_shape)
        else:
            evidence = [{'check_id':c['check_id'], 'outcome':'indeterminate',
                'method':'final_step_brep', 'measured':[],
                'issues':['measurement_requires_one_parseable_step'], 'details':{}}
                for c in acceptance['checks']]
        result['acceptance'] = {'contract_sha256':digest, 'evidence':evidence}
        result['acceptance_contract'] = acceptance
        by_id = {e['check_id']:e for e in evidence}
        outcomes = [by_id[c['check_id']]['outcome'] for c in acceptance['checks'] if c['required']]
        issues.extend(_acceptance_issue_strings(acceptance, evidence))
        if acceptance.get('unresolved'):
            outcomes.append('indeterminate');issues.append('acceptance:unresolved_requirements')
        if acceptance.get('verification_limits'):
            outcomes.append('indeterminate');issues.append('acceptance:verification_unavailable')
        # A separate manual criterion stays pending after a measured fault is
        # repaired. Missing intent and tool capability gaps still block repair.
        if acceptance.get('unresolved') or (acceptance.get('verification_limits')
                                             and not acceptance.get('manual_review_only')):
            result['outcome'] = 'indeterminate'
        elif result['outcome'] != 'failed':
            if 'failed' in outcomes:result['outcome']='failed'
            elif 'indeterminate' in outcomes:result['outcome']='indeterminate'
    return result
