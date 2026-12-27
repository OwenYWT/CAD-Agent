"""Independent measurements of exported BRep, never generated-plan assertions.

Unsupported or ambiguous measurements return indeterminate. Units are mm, mm³,
or an exact count. Numerical tolerance comes from OCCT, not a percentage of the
requested dimension. No benchmark IDs or modeling recipes belong in this file.
"""
from __future__ import annotations

import math
from functools import cached_property

if __package__:
    from app.contracts import hole_populations
    from app.contracts.measurement_binding import bind_measurement_scope, translated_scope
else:
    import hole_populations
    from measurement_binding import bind_measurement_scope, translated_scope


class MeasurementSelectionError(ValueError):
    """The measurement target is missing or ambiguous; changing CAD is not evidence."""
    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details or {}


class MeasurementKernelError(ValueError):
    def __init__(self, message, *, stage, native_error=None):
        super().__init__(message)
        self.details = {'stage': stage, 'native_error': native_error or message}


class MeasurementCoverageError(ValueError):
    """A valid measurement target contains boundaries the inventory cannot cover."""


def _measurement_common(left, right, stage):
    return _measurement_boolean(left, right, stage)


def _measurement_boolean(left, right, stage, *, difference=False, separate_solids=False):
    """A completed empty Boolean is distinct from a failed Boolean.

    Inspect the native result before CadQuery wraps it: wrapping a successful
    null result itself can raise. Non-destructive mode preserves source BReps.
    """
    import cadquery as cq
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut
    from OCP.TopTools import TopTools_ListOfShape
    operation = 'cut' if difference else 'common'
    try:
        arguments, tools = TopTools_ListOfShape(), TopTools_ListOfShape()
        arguments.Append(left.wrapped)
        if separate_solids:
            # A touching compound used as one OCCT tool can join disconnected
            # air volumes despite a valid result and exact volume conservation.
            members = right.Solids()
            if not members:
                raise MeasurementKernelError('no solid material for air partition', stage=stage)
            for member in members:
                tools.Append(member.wrapped)
        else:
            tools.Append(right.wrapped)
        builder = BRepAlgoAPI_Cut() if difference else BRepAlgoAPI_Common()
        builder.SetArguments(arguments)
        builder.SetTools(tools)
        builder.SetNonDestructive(True)
        builder.Build()
        # cadquery-ocp 7.9 exposes IsDone, but not HasErrors. Check the latter
        # too on bindings that expose it; never infer success from error text.
        has_errors = getattr(builder, 'HasErrors', None)
        if not builder.IsDone() or (callable(has_errors) and has_errors()):
            raise MeasurementKernelError(f'OCCT {operation} did not complete', stage=stage)
        native = builder.Shape()
        if native.IsNull():
            return None
        result = cq.Shape.cast(native)
        if not result.isValid():
            raise MeasurementKernelError(f'OCCT {operation} produced invalid geometry', stage=stage)
        return result
    except MeasurementKernelError:
        raise
    except Exception as exc:
        raise MeasurementKernelError(f'OCCT {operation} failed', stage=stage,
            native_error=f'{type(exc).__name__}: {exc}') from exc


def _positive_face_patches(shape, tolerance):
    return [] if shape is None else [f for f in shape.Faces() if f.Area() > tolerance*tolerance]


def _air_partition(box, shape, tolerance, stage, *, enclosing=False):
    """Subtract every member in one non-destructive cut. Check the partition
    against independently clipped material, including any coincident members.
    """
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    # Fixed quadrature can disagree on two trims of the same spline. Integrate
    # across knot spans and charge the estimated error to the precision budget.
    bounds = _geometric_bounds(box)
    epsilon = tolerance / math.dist(bounds[:3], bounds[3:])
    errors = []

    def volume(solid):
        properties = GProp_GProps()
        try:
            relative = BRepGProp.VolumePropertiesGK_s(solid.wrapped, properties, epsilon, True, True)
        except Exception as exc:
            raise MeasurementKernelError('OCCT volume integration failed', stage=stage,
                                         native_error=f'{type(exc).__name__}: {exc}') from exc
        value = properties.Mass()
        if not math.isfinite(relative) or relative < 0 or not math.isfinite(value) or value <= 0:
            raise MeasurementKernelError('invalid integrated solid volume', stage=stage)
        errors.append(value * relative)
        return value

    void = _measurement_boolean(box, shape, stage, difference=True, separate_solids=True)
    solids = shape.Solids()
    parts = []
    for solid in solids:
        part = solid if enclosing else _measurement_common(box, solid, stage)
        if part is not None:
            parts.extend(volume(s) for s in part.Solids())
    material = math.fsum(parts)
    volumes = [volume(s) for s in void.Solids()] if void is not None else []
    error = math.fsum(errors)
    area = box.Area() + shape.Area() + (void.Area() if void is not None else 0.)
    if (not math.isfinite(area) or area <= 0
            or abs(material + math.fsum(volumes) - box.Volume()) + error > tolerance * area):
        raise MeasurementKernelError('air and member volumes do not partition the region', stage=stage)
    return void, dict(schema_version='void-partition.v1', solid_count=len(solids),
                      material_mm3=material, air_mm3=volumes, boundary_area_mm2=area, integration_error_mm3=error)


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b))


def _unit(axis):
    length = math.hypot(*axis)
    if not length:
        raise ValueError("measurement axis is zero")
    return tuple(x/length for x in axis)


def _axis_point(point, axis):
    return _sub(point, tuple(_dot(point, axis)*v for v in axis))


def _distance(a, b):
    return math.hypot(*_sub(a, b))


def _geometric_bounds(shape):
    """Underlying BRep extrema, without triangulation or shape-tolerance padding."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape.wrapped, box, False, False)
    if box.IsVoid() or box.IsOpen():
        raise ValueError('geometric bounds are empty or unbounded')
    bounds = box.Get()
    if not all(math.isfinite(v) for v in bounds):
        raise ValueError('geometric bounds are not finite')
    return bounds


def _surface_clearance(shape, scope, tolerance):
    """OCCT extremum of full trimmed faces, rather than selected-point distance.

Selection probes identify surfaces; they are not samples used to certify an
unsampled region. This is minimum Euclidean clearance, not normal wall thickness.
"""
    import cadquery as cq
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    probes = scope.get('centers_mm', [])
    if len(probes) != 2:
        raise ValueError('surface clearance requires two explicit surface points')
    all_faces = shape.Faces()
    faces, indices = [], []
    for probe in probes:
        vertex = cq.Vertex.makeVertex(*probe)
        matches = [(i, f) for i, f in enumerate(all_faces) if f.distance(vertex) <= tolerance]
        if len(matches) != 1:
            raise MeasurementSelectionError('surface point does not identify exactly one trimmed face')
        index, face = matches[0]
        # Boundary/seam probes do not unambiguously express a surface interior.
        if any(edge.distance(vertex) <= tolerance for edge in face.Edges()):
            raise MeasurementSelectionError('surface selection point lies on a boundary or seam')
        indices.append(index); faces.append(face)
    if indices[0] == indices[1]:
        raise MeasurementSelectionError('surface clearance requires distinct faces')
    extrema = BRepExtrema_DistShapeShape(faces[0].wrapped, faces[1].wrapped)
    extrema.SetDeflection(tolerance)
    extrema.Perform()
    if not extrema.IsDone() or extrema.NbSolution() < 1:
        raise ValueError('OCCT surface distance did not converge')
    distance = float(extrema.Value())
    if not math.isfinite(distance) or distance < 0:
        raise ValueError('OCCT returned an invalid surface distance')
    return distance, {
        'scope': 'minimum Euclidean distance over the two complete trimmed faces',
        'normal_wall_thickness': 'unverified', 'other_faces': 'unverified',
        'face_indices': indices, 'face_geometry': [f.geomType() for f in faces],
        'face_area_mm2': [f.Area() for f in faces],
        'closest_points_mm': [list(extrema.PointOnShape1(1).Coord()), list(extrema.PointOnShape2(1).Coord())],
        'extremum_solutions': extrema.NbSolution(),
    }


def _outer_chamfer_reference(shape, setback, tolerance):
    """Construct the required cut on the baseline, independently of the submitted part."""
    solids = shape.Solids()
    if len(solids) != 1:
        raise MeasurementSelectionError('outer chamfer requires a single baseline solid')
    solid = solids[0]
    inventory = []
    _cylindrical_voids(solid, tolerance, boundary_faces=inventory)
    vertices = [v.Center() for v in solid.Vertices()]
    for face, info in zip(solid.Faces(), inventory):
        if face.geomType() == 'CYLINDER' and info['classification'] == 'inward_round':
            continue
        if face.geomType() != 'PLANE' or any(
                (p - face.Center()).dot(face.normalAt()) > tolerance for p in vertices):
            raise MeasurementSelectionError('outer chamfer needs supporting planes and cylindrical bores')
    edges, indices = [], []
    for i, edge in enumerate(solid.Edges()):
        adjacent = edge.ancestors(solid, 'Face').Faces()
        if len(adjacent) == 2 and all(face.geomType() == 'PLANE' for face in adjacent):
            if edge.geomType() != 'LINE' or any(
                    not any(e.isSame(edge) for e in f.outerWire().Edges()) for f in adjacent):
                raise MeasurementSelectionError('ambiguous outer edge')
            edges.append(edge)
            indices.append(i)
    if not edges:
        raise MeasurementSelectionError('no eligible outer edges')
    try:
        expected = solid.chamfer(setback, None, edges)
    except Exception as exc:
        raise MeasurementSelectionError('unable to construct the required outer chamfer') from exc
    if not expected.isValid() or len(expected.Solids()) != 1 or not 0 < expected.Volume() < solid.Volume():
        raise MeasurementSelectionError('invalid reference chamfer')
    return expected, indices


def _planar_gap(shape, scope, tolerance):
    """Bind an unambiguous planar opening to real faces, independently of nominal.

    Opposed normals and projected overlap are insufficient: the complete normal
    prism between the overlapping faces must also be empty of material.
    """
    import cadquery as cq
    if shape.isNull() or not shape.isValid() or not shape.Solids():
        raise MeasurementKernelError('planar gap requires valid material BRep', stage='input')
    axis = _unit(scope['axis']) if scope.get('axis') else None
    datum = scope.get('gap_datum_mm')
    station = cq.Vertex.makeVertex(*datum) if datum is not None else None
    region = None
    if scope.get('region_min_mm') is not None:
        lo, hi = scope['region_min_mm'], scope['region_max_mm']
        if any(b-a <= tolerance for a, b in zip(lo, hi)):
            raise MeasurementSelectionError('planar gap selection region has no volume')
        region = cq.Solid.makeBox(*(b-a for a, b in zip(lo, hi)), pnt=cq.Vector(*lo))
    faces = [(i, face) for i, face in enumerate(shape.Faces()) if face.geomType() == 'PLANE']
    if len(faces) * (len(faces)-1) // 2 > 4096:
        raise MeasurementSelectionError('planar gap face-pair verification budget exceeded')
    pairs = []
    empty_intersections = 0
    for position, (i, first) in enumerate(faces):
        normal = first.normalAt().normalized()
        if axis and abs(abs(_dot(normal.toTuple(), axis))-1) > 1e-9:
            continue
        for j, second in faces[position+1:]:
            if normal.dot(second.normalAt().normalized()) > -1 + 1e-9:
                continue
            distance = (second.Center()-first.Center()).dot(normal)
            if distance <= tolerance:
                continue
            lower = _measurement_common(first, region, 'clip_lower') if region is not None else first
            upper = _measurement_common(second, region, 'clip_upper') if region is not None else second
            if not _positive_face_patches(lower, tolerance) or not _positive_face_patches(upper, tolerance):
                empty_intersections += 1
                continue
            overlap = _measurement_common(lower, upper.translate(normal * -distance), 'projected_overlap')
            patches = _positive_face_patches(overlap, tolerance)
            if not patches:
                empty_intersections += 1
                continue
            volume, error, area = 0.0, 0.0, 0.0
            contains_station = station is None
            for patch in patches:
                try:
                    prism = cq.Solid.extrudeLinear(patch.outerWire(), patch.innerWires(), normal * distance)
                except Exception as exc:
                    raise MeasurementKernelError('planar gap prism construction failed', stage='normal_prism',
                        native_error=f'{type(exc).__name__}: {exc}') from exc
                if not prism.isValid() or len(prism.Solids()) != 1:
                    raise MeasurementKernelError('planar gap normal prism is invalid', stage='normal_prism')
                if station is not None and prism.isInside(cq.Vector(*datum), tolerance):
                    contains_station |= all(face.distance(station) > tolerance for face in prism.Faces())
                material = _measurement_common(prism, shape, 'intervening_material')
                volume += sum(abs(solid.Volume()) for solid in material.Solids()) if material is not None else 0.
                error += prism.Area()*tolerance
                area += patch.Area()
            if contains_station and volume <= error:
                pairs.append({'face_indices': [i, j], 'distance_mm': distance,
                    **({'gap_datum_mm':datum} if datum is not None else {}),
                    'axis': normal.toTuple(), 'overlap_area_mm2': area,
                    'intervening_material_mm3': volume, 'boolean_volume_tolerance_mm3': error})
    if len(pairs) != 1:
        raise MeasurementSelectionError(f'planar gap requires exactly one opposing unobstructed face pair; found {len(pairs)}',
                details={'candidate_pairs': pairs, 'candidate_count': len(pairs), 'scope': scope,
                    'reason': 'no_pair' if not pairs else 'ambiguous_pair', 'stage': 'pair_selection',
                    'empty_intersections': empty_intersections})
    pair = pairs[0]
    return pair['distance_mm'], {**pair, 'binding': 'unique_opposing_planar_faces',
        'selection_uses_nominal': False, 'manufacturing_fit': 'unverified'}


def _closed_offset_wall(shape, face, tolerance):
    """Exact normal-offset proof for complete spherical/toroidal boundaries.

Analytic identity proves constant normal distance; an independent BRep Boolean
proves the *whole* swept layer contains material. It also detects hidden cavities.
Freeform surfaces without a proven offset correspondence remain unverified.
"""
    import cadquery as cq
    from OCP.BRepAdaptor import BRepAdaptor_Surface

    def signature(item):
        kind = item.geomType()
        if kind not in {'SPHERE', 'TORUS'}:
            return None
        s = BRepAdaptor_Surface(item.wrapped, True)
        native = s.Sphere() if kind == 'SPHERE' else s.Torus()
        center = native.Location().Coord()
        minor = native.Radius() if kind == 'SPHERE' else native.MinorRadius()
        major = 0 if kind == 'SPHERE' else native.MajorRadius()
        if minor <= tolerance or (kind == 'TORUS' and major <= minor+tolerance):
            return None
        area = 4*math.pi*minor**2 if kind == 'SPHERE' else 4*math.pi**2*major*minor
        if abs(item.Area()-area) > area*tolerance/minor:
            return None  # Trimmed or incomplete boundary.
        axis = _unit(native.Position().Direction().Coord())
        u = (s.FirstUParameter()+s.LastUParameter())/2
        v = (s.FirstVParameter()+s.LastVParameter())/2
        p = s.Value(u, v).Coord()
        radial = _sub(p, center)
        if major:
            planar = _sub(radial, tuple(_dot(radial,axis)*a for a in axis))
            radial = _sub(radial, tuple(major*a for a in _unit(planar)))
        orientation = _dot(item.normalAt(cq.Vector(*p)).toTuple(), radial)
        return {'kind': kind, 'center': center, 'axis': axis, 'minor': minor,
                'major': major, 'orientation': orientation}

    selected = signature(face)
    if selected is None:
        raise ValueError('selected curved surface has no certified normal-offset correspondence')
    candidates = []
    for other in shape.Faces():
        match = signature(other)
        if (match is None or match['kind'] != selected['kind']
                or _distance(match['center'], selected['center']) > tolerance
                or abs(match['major']-selected['major']) > tolerance
                or match['orientation']*selected['orientation'] >= 0
                or (selected['major'] and abs(abs(_dot(match['axis'],selected['axis']))-1) > tolerance)):
            continue
        outer, inner = sorted([match,selected], key=lambda s:s['minor'], reverse=True)
        if outer['orientation'] <= 0 or inner['orientation'] >= 0:
            continue
        def primitive(s):
            if s['kind'] == 'SPHERE':
                return cq.Solid.makeSphere(s['minor'], s['center'], angleDegrees1=-90, angleDegrees2=90)
            return cq.Solid.makeTorus(s['major'], s['minor'], s['center'], s['axis'])
        layer = primitive(outer).cut(primitive(inner))
        if not layer.isValid() or len(layer.Solids()) != 1:
            continue
        missing = layer.cut(shape).Volume()
        error = layer.Area()*tolerance
        if missing <= error:
            candidates.append((outer['minor']-inner['minor'], missing, error, layer))
    if len(candidates) != 1:
        raise ValueError('normal-offset boundary or complete material layer is missing or ambiguous')
    depth, missing, error, layer = candidates[0]
    return depth, {'scope':'entire selected closed analytic surface',
        'certified_area_mm2': face.Area(), 'surface_geometry': selected['kind'],
        'missing_material_mm3': missing, 'boolean_volume_tolerance_mm3': error}, layer


def _general_normal_wall(shape, face, point, tolerance):
    """Certify a complete curved face using its actual normal offset and material.

The depth comes from an independent material intersection at the explicit
selection point, never from the requested nominal. A local witness alone cannot
pass: the entire offset boundary and swept material layer must also be proven.
Unsupported offsets, folds and incomplete boundary correspondence fail closed.
"""
    import cadquery as cq
    from OCP.BRepOffsetAPI import BRepOffsetAPI_MakeOffsetShape, BRepOffsetAPI_MakeThickSolid
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Check

    normal = face.normalAt(point).normalized()
    reach = shape.BoundingBox().DiagonalLength + (point-shape.Center()).Length
    line = cq.Edge.makeLine(point-normal*reach, point+normal*reach)
    intervals = []
    for edge in shape.intersect(line).Edges():
        ends = sorted([(edge.startPoint()-point).dot(normal), (edge.endPoint()-point).dot(normal)])
        if min(abs(x) for x in ends) <= tolerance and ends[1]-ends[0] > tolerance:
            intervals.append(ends)
    if len(intervals) != 1:
        raise ValueError('normal ray has no unique boundary-adjacent material interval')
    depth = intervals[0][1]-intervals[0][0]
    other_faces = [f for f in shape.Faces() if not f.wrapped.IsSame(face.wrapped)]
    certificates = []
    diagnostics = []
    for sign in (-1, 1):
        try:
            builder = BRepOffsetAPI_MakeOffsetShape()
            builder.PerformBySimple(face.wrapped, sign*depth)
            thickener = BRepOffsetAPI_MakeThickSolid()
            thickener.MakeThickSolidBySimple(face.wrapped, sign*depth)
            if not builder.IsDone() or not thickener.IsDone():
                diagnostics.append('offset_construction_not_done'); continue
            boundary = cq.Shape.cast(builder.Shape())
            layer = cq.Shape.cast(thickener.Shape())
            if (len(layer.Solids()) != 1 or layer.Volume() <= 0 or not layer.isValid()
                    or not BRepAlgoAPI_Check(layer.wrapped).IsValid()):
                diagnostics.append('offset_layer_invalid_or_self_intersecting'); continue
            area_error = sum(e.Length() for e in boundary.Edges())*tolerance + tolerance**2
            uncovered = boundary.cut(*other_faces, tol=tolerance).Area()
            missing = layer.cut(shape, tol=tolerance).Volume()
            volume_error = layer.Area()*tolerance
            if uncovered > area_error or missing > volume_error:
                diagnostics.append('offset_boundary_or_entire_material_layer_not_matched'); continue
            certificates.append(({'scope':'entire selected trimmed curved face',
                'surface_geometry':face.geomType(), 'certified_area_mm2':face.Area(),
                'normal_witness_point_mm':list(point.toTuple()),
                'normal_witness_interval_mm':intervals[0],
                'offset_boundary_area_mm2':boundary.Area(), 'uncovered_boundary_area_mm2':uncovered,
                'boundary_area_tolerance_mm2':area_error, 'missing_material_mm3':missing,
                'boolean_volume_tolerance_mm3':volume_error, 'self_intersections_checked':True}, layer))
        except Exception as exc:
            diagnostics.append(f'{type(exc).__name__}:{exc}')
    if len(certificates) != 1:
        raise ValueError('whole curved-face normal wall not certified: '+ '; '.join(diagnostics))
    return depth, *certificates[0]


def _planar_normal_wall(shape, face, point, tolerance, row):
    import cadquery as cq
    normal = face.normalAt(point)
    opposite=[f for f in shape.Faces() if f.geomType()=='PLANE'
        and f.normalAt().dot(normal)<-1+tolerance]
    distances=[]
    for f in opposite:
        depth=-(f.Center()-point).dot(normal)
        if depth>tolerance and all(abs(depth-d)>tolerance for d in distances):distances.append(depth)
    layer = None
    for depth in sorted(distances):
        translated=face.translate((-normal*depth).toTuple())
        coverage=[f for f in opposite if abs((f.Center()-point).dot(normal)+depth)<=tolerance]
        # The whole opposing surface must exist, not just one
        # sampled ray. The swept prism must contain no void.
        if translated.cut(*coverage).Area()>sum(e.Length() for e in face.Edges())*tolerance:continue
        prism=cq.Solid.extrudeLinear(face.outerWire(),face.innerWires(),-normal*depth)
        if not prism.isValid() or len(prism.Solids())!=1 or prism.Volume()<=0:
            continue
        if prism.cut(shape).Volume()<=prism.Area()*tolerance:
            row['measured']=[depth];layer=prism;break
    row['method']='whole_planar_face_opposed_boundary_and_material_prism'
    row['details']['scope']='entire selected planar face; not every wall of the part'
    row['details']['certified_area_mm2']=face.Area() if row['measured'] else 0
    return layer


def _continuous_normal_wall(shape, tolerance):
    """Cover all material with independently certified constant-normal layers.

    A ray only proposes a measured depth. Complete opposing boundary, material,
    validity and coverage tests are required. The requested nominal is never an
    input to construction or selection. Overlapping competing layers which add
    new material remain ambiguous, rather than concealing a thick junction.
    """
    import cadquery as cq
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    candidates = []
    rejected = []
    for solid_index, solid in enumerate(shape.Solids()):
        for face_index, face in enumerate(solid.Faces()):
            try:
                analytic = None
                if face.geomType() in {'SPHERE', 'TORUS'}:
                    try:
                        analytic = _closed_offset_wall(solid, face, tolerance)
                    except ValueError:
                        pass  # A trimmed analytic patch can still have a general offset proof.
                if analytic:
                    depth, details, layer = analytic
                else:
                    surface=BRepAdaptor_Surface(face.wrapped,True)
                    u=(surface.FirstUParameter()+surface.LastUParameter())/2
                    v=(surface.FirstVParameter()+surface.LastVParameter())/2
                    point=cq.Vector(*surface.Value(u,v).Coord())
                    vertex=cq.Vertex.makeVertex(*point.toTuple())
                    if face.distance(vertex)>tolerance or any(e.distance(vertex)<=tolerance for e in face.Edges()):
                        raise ValueError('no unambiguous interior witness for this face')
                    if face.geomType()=='PLANE':
                        row={'measured':[], 'details':{}}
                        layer=_planar_normal_wall(solid,face,point,tolerance,row)
                        if layer is None:
                            raise ValueError('complete planar normal layer not certified')
                        depth, details=row['measured'][0],row['details']
                    else:
                        depth, details, layer=_general_normal_wall(solid,face,point,tolerance)
                if not math.isfinite(depth) or depth<=tolerance or not layer.isValid() or layer.Volume()<=0:
                    raise ValueError('normal layer is invalid')
                candidates.append((depth, solid_index, face_index, layer, details))
            except Exception as exc:
                rejected.append({'solid_index':solid_index,'face_index':face_index,'reason':str(exc)})
    covered=None
    selected=[]
    for depth, solid_index, face_index, layer, details in sorted(candidates,key=lambda c:c[:3]):
        uncertainty=layer.Area()*tolerance
        if covered is not None:
            if layer.cut(covered).Volume()<=uncertainty:
                continue
            if layer.intersect(covered).Volume()>uncertainty:
                continue  # Cannot certify a junction by superposing two walls.
        covered=layer if covered is None else covered.fuse(layer)
        if not covered.isValid():
            raise ValueError('normal-layer union is invalid')
        selected.append({'thickness_mm':depth,'solid_index':solid_index,'face_index':face_index,
                         'certificate':details})
    if covered is None:
        raise ValueError('no complete normal material layers could be certified')
    missing=shape.cut(covered).Volume()
    extra=covered.cut(shape).Volume()
    error=(shape.Area()+covered.Area())*tolerance
    if missing>error or extra>error:
        raise ValueError(f'normal layers do not cover the whole part: uncovered={missing}, extra={extra}, numerical_volume_tolerance={error}')
    return [item['thickness_mm'] for item in selected], {
        'scope':'entire part material covered by nonoverlapping certified normal-offset layers',
        'uncovered_material_mm3':missing,'extra_material_mm3':extra,
        'boolean_volume_tolerance_mm3':error,'layers':selected,
        'unusable_face_certificates':rejected,
        'inference':'interior witnesses determine candidate depths; whole-boundary and whole-material proofs determine coverage',
    }


def _cylindrical_voids(shape, tolerance, *, boundary_faces=None):
    """Group concave complete cylindrical segments into coaxial passages.

    A bore split into faces at a seam or counterbore remains one passage.
    Incomplete angular surfaces are not silently treated as round holes. Every
    original face is accounted for, including surfaces the detector cannot
    classify. An unrecognized surface is never evidence of an absent bore.
    """
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    groups = []
    for face_index, face in enumerate(shape.Faces()):
        kind = face.geomType()
        boundary = {'face_index': face_index, 'surface_type': kind,
                    'wire_count': len(face.Wires()),
                    'classification': 'planar' if kind == 'PLANE' else 'unresolved'}
        if boundary_faces is not None:
            boundary_faces.append(boundary)
        if kind not in {"CYLINDER", "CONE"}:
            continue
        surface = BRepAdaptor_Surface(face.wrapped, True)
        is_cylinder = face.geomType() == "CYLINDER"
        cylinder = surface.Cylinder() if is_cylinder else surface.Cone()
        axis = _unit(cylinder.Axis().Direction().Coord())
        if next(v for v in axis if abs(v) > tolerance) < 0:
            axis = tuple(-v for v in axis)
        location = cylinder.Location().Coord()
        origin = _axis_point(location, axis)
        u = (surface.FirstUParameter()+surface.LastUParameter())/2
        v = (surface.FirstVParameter()+surface.LastVParameter())/2
        point = surface.Value(u, v).Coord()
        radial = _sub(_axis_point(point, axis), origin)
        normal = face.normalAt(__import__('cadquery').Vector(*point)).toTuple()
        orientation = _dot(normal, radial)
        boundary['normal_radial_dot'] = orientation
        if orientation > 0:
            boundary['classification'] = 'outward_round'
            continue  # An outside boss is not a hole.
        if not math.isfinite(orientation) or orientation >= 0:
            continue  # A singular/ambiguous normal cannot classify this face.
        boundary['classification'] = 'inward_round'
        ends = [surface.Value(u, t).Coord() for t in (surface.FirstVParameter(), surface.LastVParameter())]
        ordered_ends = sorted(ends, key=lambda p: _dot(p, axis))
        interval = [_dot(p, axis) for p in ordered_ends]
        segment = {"radius": float(cylinder.Radius()) if is_cylinder else None, "interval": interval,
                   "end_radii": [_distance(_axis_point(p, axis), origin) for p in ordered_ends],
                   "face_index": face_index,
                   "largest_radius":max(_distance(_axis_point(p,axis),origin) for p in ends),
                   "angular_span": abs(surface.LastUParameter()-surface.FirstUParameter())}
        group = next((g for g in groups if _distance(g['axis'], axis) < tolerance
                      and _distance(g['origin'], origin) < tolerance), None)
        if group is None:
            group = {'axis': axis, 'origin': origin, 'segments': []}
            groups.append(group)
        group['segments'].append(segment)
    passages = []
    for group in groups:
        ordered = sorted(group['segments'], key=lambda s:s['interval'][0])
        components = []
        for segment in ordered:
            if not components or segment['interval'][0] > components[-1]['end']+tolerance:
                components.append({'segments':[], 'start':segment['interval'][0], 'end':segment['interval'][1]})
            component = components[-1]
            component['segments'].append(segment)
            component['end'] = max(component['end'], segment['interval'][1])
        for component in components:
            # Require complete circles on every axial/radius band. Tangential
            # openings or arbitrary side cuts need a more general void detector.
            bands = []
            for s in component['segments']:
                band = next((b for b in bands if b['radius'] is not None and s['radius'] is not None
                             and abs(b['radius']-s['radius']) <= tolerance
                             and max(abs(a-bb) for a,bb in zip(b['interval'],s['interval'])) <= tolerance),None)
                if band is None:
                    bands.append(dict(s))
                else:
                    band['angular_span'] += s['angular_span']
            complete = all(abs(s['angular_span']-2*math.pi) <= tolerance for s in bands)
            cylinders = [s for s in bands if s['radius'] is not None]
            if not cylinders:
                continue  # Pure conical voids are outside the round-bore contract.
            shaft_radius=min(s['radius'] for s in cylinders)
            passages.append({**group, **component, 'complete':complete,
                             'diameter':2*shaft_radius,
                             'largest_section_diameter':2*max(s['largest_radius'] for s in bands),
                             'shaft_length':sum(s['interval'][1]-s['interval'][0] for s in cylinders if abs(s['radius']-shaft_radius)<=tolerance),
                             'depth':component['end']-component['start']})
    return passages


def _rectangle_pitches(centres, tolerance):
    from itertools import combinations
    if len(centres) != 4:
        raise MeasurementSelectionError('expected four mounting centres')
    a,b,c,d,e,f = sorted(math.dist(p,q) for p,q in combinations(centres,2))
    if a <= tolerance or max(b-a,d-c,f-e,abs(math.hypot(a,c)-e)) > tolerance:
        raise MeasurementSelectionError('mounting centres do not form a rectangle')
    return a,c


def _square_rim(shape, tolerance):
    bounds = _geometric_bounds(shape)
    rims = [wire for face in shape.Faces()
            if face.geomType() == 'PLANE' and abs(_geometric_bounds(face)[2] - bounds[5]) <= tolerance
            for wire in face.innerWires()]
    if len(shape.Solids()) != 1 or len(rims) != 1:
        raise MeasurementSelectionError('expected one solid with a unique inner rim at its top plane')
    edges = rims[0].Edges()
    if len(edges) != 4 or any(edge.geomType() != 'LINE' for edge in edges):
        raise MeasurementSelectionError('inner rim does not have four straight sides')
    directions = [(edge.endPoint()-edge.startPoint()).normalized() for edge in edges]
    for direction in directions:
        if sum(abs(direction.dot(other)) <= 1e-7 for other in directions) != 2:
            raise MeasurementSelectionError('inner rim is not rectangular')
    return rims[0], [edge.Length() for edge in edges], bounds


def _sealed_cavity(shape, rim, bounds, tolerance):
    import cadquery as cq

    x, y, z, xmax, ymax, top = bounds
    margin = max(xmax-x, ymax-y, top-z) * 0.05
    surround = cq.Solid.makeBox(xmax-x+4*margin, ymax-y+4*margin, top-z+4*margin,
                                cq.Vector(x-2*margin, y-2*margin, z-2*margin))
    # Cover only the mouth. A leak elsewhere must still connect to exterior air.
    plug = cq.Solid.extrudeLinear(rim, [], cq.Vector(0, 0, margin))
    void, _ = _air_partition(surround, shape, tolerance, 'cavity_void')
    if void is None:
        raise MeasurementKernelError('missing surrounding air', stage='cavity_void')
    air = _measurement_boolean(void, plug, 'cavity_cap', difference=True)
    if air is None:
        raise MeasurementKernelError('missing surrounding air', stage='cavity_cap')
    probe = rim.Center() - cq.Vector(0, 0, 10*tolerance)
    exterior = cq.Vector(x-margin, y-margin, z-margin)
    inside = [i for i, solid in enumerate(air.Solids()) if solid.isInside(probe, tolerance)]
    outside = [i for i, solid in enumerate(air.Solids()) if solid.isInside(exterior, tolerance)]
    if len(inside) != 1 or len(outside) != 1:
        raise MeasurementSelectionError('cavity and exterior probes must lie in unique air volumes')
    return int(inside != outside)


def _closed_brep_topology(shape):
    """Euler data of complete shells, independent of analytic surface type.

    A face with n boundary wires contributes 2-n, not one. Degenerate edges
    (e.g. sphere poles) contribute no edge. Seam edges remain counted once.
    """
    from OCP.BRep import BRep_Tool
    if not shape.isValid() or not shape.Solids():
        raise MeasurementKernelError('invalid whole BRep in coverage proof', stage='hole_inventory_coverage')
    faces = shape.Faces()
    return [{'shells': [{'closed': shell.Closed(), 'vertices': len(shell.Vertices()),
        'edges': sum(not BRep_Tool.Degenerated_s(edge.wrapped) for edge in shell.Edges()),
        'face_indices': [next(i for i, original in enumerate(faces) if original.wrapped.IsSame(face.wrapped))
                         for face in shell.Faces()],
        'face_wire_counts': [len(face.Wires()) for face in shell.Faces()]}
        for shell in solid.Shells()]} for solid in shape.Solids()]


def _hole_inventory_coverage(shape, passages, boundary_faces, tolerance, exterior):
    """Account for every source face before checking passage fills and handles.

    The source and filled BReps both participate in the proof. Unknown conical,
    polygonal or spline through passages cannot disappear from the Euler data.
    Genus alone cannot exclude a blind bore: every inward round face must also
    belong to a measured passage, and every other curved face needs an explicit
    classifier. Unknown surfaces (including NURBS equivalents) leave coverage
    unproven, regardless of their size or Boolean volume residual. Planar open
    box cavities remain supported. Neither target values
    nor a generated model's feature labels are used. Only temporary BReps are
    filled; the exported artifact and frozen requirements are never changed.
    """
    import cadquery as cq
    owners = {}
    for index, passage in enumerate(passages):
        for segment in passage['segments']:
            face_index = segment['face_index']
            if face_index in owners:
                raise MeasurementKernelError('face belongs to multiple passages', stage='hole_inventory_coverage')
            owners[face_index] = index
    boundary = [dict(face) for face in boundary_faces]
    for face in boundary:
        if face['classification'] == 'inward_round' and face['face_index'] in owners:
            face.update(classification='passage_wall', passage_index=owners[face['face_index']])
    coverage = {'schema_version': 'hole-coverage.v2',
        'method': 'whole_boundary_classification_and_passage_fill',
        'source_topology': _closed_brep_topology(shape), 'passages': [],
        'boundary_faces': boundary,
        'unrepresented_analytic_faces': [f['face_index'] for f in boundary if f['classification'] == 'inward_round'],
        'incomplete_passages': [i for i, p in enumerate(passages) if not p['complete']],
        'source_volume_mm3': sum(s.Volume() for s in shape.Solids()),
        'material_overlap_mm3': 0., 'fill_volume_mm3': 0., 'surface_area_mm2': shape.Area()}
    fills = []
    for passage in passages:
        measured = {key: passage[key] for key in ('diameter', 'largest_section_diameter',
            'depth', 'shaft_length', 'axis', 'origin', 'start', 'end')}
        measured['face_indices'] = sorted(s['face_index'] for s in passage['segments'])
        value, proof = _through_passage(shape, passage, tolerance, exterior)
        measured.update(through=value, through_evidence=proof)
        coverage['passages'].append(measured)
        # Coaxial surface splits represent one segment. Fill their union once.
        segments = []
        for segment in passage['segments']:
            key = (*segment['interval'], *segment['end_radii'])
            if any(max(abs(a-b) for a, b in zip(key, seen)) <= tolerance for seen in segments):
                continue
            segments.append(key)
            lo, hi = segment['interval']
            start = cq.Vector(*(o+a*lo for o, a in zip(passage['origin'], passage['axis'])))
            direction = cq.Vector(*passage['axis'])
            if segment['radius'] is not None:
                fill = cq.Solid.makeCylinder(segment['radius'], hi-lo, start, direction)
            else:
                fill = cq.Solid.makeCone(*segment['end_radii'], hi-lo, start, direction)
            fills.append(fill)
    restored = shape
    if fills:
        union = fills[0].fuse(*fills[1:]).clean() if len(fills) > 1 else fills[0]
        if not union.isValid():
            raise MeasurementKernelError('invalid passage fill union', stage='hole_inventory_coverage')
        overlap = _measurement_common(shape, union, 'hole_inventory_coverage')
        coverage['material_overlap_mm3'] = 0. if overlap is None else sum(s.Volume() for s in overlap.Solids())
        coverage['fill_volume_mm3'] = sum(s.Volume() for s in union.Solids())
        restored = shape.fuse(union).clean()
        coverage['surface_area_mm2'] += union.Area()
    coverage['filled_topology'] = _closed_brep_topology(restored)
    coverage['filled_volume_mm3'] = sum(s.Volume() for s in restored.Solids())
    coverage['surface_area_mm2'] += restored.Area()
    return coverage


def _scope_passages(passages, scope, tolerance):
    return [passages[i] for i in hole_populations.passage_indices(passages, scope, tolerance)]


def _exterior_void(shape, tolerance):
    """Select the connected exterior of an enclosing box minus actual material.

    A witness in the padding identifies the exterior solid; whole end-section
    intersections, not witness rays, subsequently prove the passage connection.
    """
    import cadquery as cq
    bounds = _geometric_bounds(shape)
    padding = max(math.dist(bounds[:3], bounds[3:]) * .01, tolerance * 1000)
    lo = [v-padding for v in bounds[:3]]
    hi = [v+padding for v in bounds[3:]]
    box = cq.Solid.makeBox(*(b-a for a, b in zip(lo, hi)), cq.Vector(*lo))
    void, partition = _air_partition(box, shape, tolerance, 'through_exterior_void', enclosing=True)
    witness = cq.Vector(*(v-padding/2 for v in bounds[:3]))
    exterior = [] if void is None else [s for s in void.Solids() if s.isInside(witness, tolerance)]
    if len(exterior) != 1:
        raise MeasurementKernelError('cannot certify a unique exterior void', stage='through_exterior_void')
    return exterior[0], {'region_mm':[lo,hi], 'exterior_witness_mm':list(witness.toTuple()),
                         'method':'connected_brep_void_in_padded_bounds', 'void_partition': partition}


def _through_passage(shape, passage, tolerance, exterior):
    """Prove that a complete material passage has two open end sections.

    A through-wall hole can open into a cavity. Extending its axis across the
    entire assembly confuses an unrelated opposite wall with a blind bottom.
    Test the measured shaft interval and both complete end disks instead;
    planar/curved caps and arbitrarily thin bottoms still contain material.
    Both end sections must also belong to the connected exterior void, so a
    tunnel between sealed internal chambers cannot masquerade as a through hole.
    """
    import cadquery as cq
    axis = passage['axis']
    lo, hi = passage['start'], passage['end']
    start = tuple(o+a*lo for o, a in zip(passage['origin'], axis))
    probe = cq.Solid.makeCylinder(passage['diameter']/2, hi-lo, cq.Vector(*start), cq.Vector(*axis))
    members = shape.Solids()
    solids = []
    for member in members:
        material = _measurement_common(member, probe, 'through_passage_material')
        if material is not None:
            solids.extend(material.Solids())
    volumes = [abs(s.Volume()) for s in solids]
    if any(not math.isfinite(v) or v <= 0 for v in volumes):
        raise MeasurementKernelError('blocking material has an invalid volume', stage='through_passage_material')
    caps, exterior_areas, connected = [], [], []
    for end in (lo, hi):
        center = cq.Vector(*(o+a*end for o, a in zip(passage['origin'], axis)))
        disk = cq.Face.makeFromWires(cq.Wire.makeCircle(passage['diameter']/2, center, cq.Vector(*axis)))
        blocked = [_measurement_common(disk, member, 'through_passage_end_section') for member in members]
        caps.append(sum(f.Area() for part in blocked for f in _positive_face_patches(part, tolerance)))
        open_section = _measurement_common(disk, exterior, 'through_passage_exterior_connection')
        area = sum(f.Area() for f in _positive_face_patches(open_section, tolerance))
        exterior_areas.append(area)
        area_error = sum(edge.Length() for edge in disk.Edges()) * tolerance
        connected.append(area > 0 and abs(area-disk.Area()) <= area_error)
    return int(not solids and not any(caps) and all(connected)), {'axis': axis, 'origin_mm': passage['origin'],
        'shaft_diameter_mm': passage['diameter'], 'passage_interval_mm': [lo, hi],
        'blocking_material_mm3': sum(volumes), 'blocking_solids': len(solids),
        'blocked_end_area_mm2': caps, 'exterior_end_area_mm2':exterior_areas,
        'end_sections_connected_to_exterior':connected,
        'scope': 'complete local material passage and exterior-connected end sections'}


def _protected_members(shape, region, stage, *, outside):
    # Booleans on a compound can lose members when two of them intersect.
    for solid in shape.Solids():
        part = _measurement_boolean(solid, region, stage, difference=outside) if region is not None else solid
        if part is not None:
            yield from part.Solids()


def _difference_volume(parts, tools, stage):
    total = 0.
    for part in parts:
        bounds = part.BoundingBox()
        for tool in tools:
            if part is None or not part.Solids():
                break
            if not bounds.wrapped.IsOut(tool.BoundingBox().wrapped):
                part = _measurement_boolean(part, tool, stage, difference=True)
        if part is not None:
            total += sum(abs(s.Volume()) for s in part.Solids())
    return total


def _select_component(source_shape, component_region, tolerance):
    import cadquery as cq
    lo, hi = component_region['min_mm'], component_region['max_mm']
    if any(b-a <= tolerance for a, b in zip(lo, hi)):
        raise MeasurementSelectionError('component region has no volume')
    region = cq.Solid.makeBox(*(b-a for a, b in zip(lo, hi)), cq.Vector(*lo))
    matches = []
    for index, solid in enumerate(source_shape.Solids()):
        overlap = _measurement_common(solid, region, 'component_selection')
        if overlap is not None and any(s.Volume() > 0 for s in overlap.Solids()):
            matches.append((index, solid))
    if len(matches) != 1:
        raise MeasurementSelectionError('component region must identify exactly one whole solid',
            details={'reason':'ambiguous_pair' if matches else 'selected_object_missing',
                     'stage':'component_selection','candidate_count':len(matches)})
    index, shape = matches[0]  # Retain the entire solid, including out-of-region material.
    return shape, {'solid_index':index, 'region':component_region,
        'method':'unique_positive_volume_overlap', 'clipped':False,
        'actual_bounds_mm':list(_geometric_bounds(shape)), 'selection_uses_nominal':False}


class _MeasuredShape:
    """One BRep in one measurement call. Never cache a partial face scan."""
    def __init__(self, shape, tolerance):
        self.shape = shape
        self.tolerance = tolerance
        self._installed_passages = {}

    @cached_property
    def scan(self):
        faces = []
        passages = _cylindrical_voids(self.shape, self.tolerance, boundary_faces=faces)
        return passages, faces

    @property
    def passages(self):
        return self.scan[0]

    @cached_property
    def exterior(self):
        return _exterior_void(self.shape, self.tolerance)

    @cached_property
    def coverage(self):
        passages, faces = self.scan
        return _hole_inventory_coverage(self.shape, passages, faces, self.tolerance,
                                        self.exterior[0] if passages else None)

    @cached_property
    def members(self):
        return self.shape.Solids()

    @cached_property
    def bounds(self):
        return [list(_geometric_bounds(member)) for member in self.members]

    def inventory(self, check, scope, cache, details):
        """A regional query can only exclude a member by its measured extent.
        Certify every remaining member before selecting holes. Recheck the
        selected shafts against all installed material, even outside the box.
        """
        tolerance = self.tolerance
        if len(self.members) > 1 and hole_populations.regional_assembly_scope(scope):
            inventory = dict(schema_version='hole-inventory.v3', member_bounds_mm=self.bounds,
                             members=[], selected_indices=[], passages=[])
            details['hole_inventory'] = inventory
            inventory['complete'] = False
            for index in hole_populations.candidate_members(self.bounds, scope, tolerance):
                member = cache.setdefault(('member', index), _MeasuredShape(self.members[index], tolerance))
                coverage = member.coverage
                inventory['members'].append(dict(solid_index=index, coverage=coverage))
                self._verify_member(coverage, check)
                selected = hole_populations.passage_indices(coverage['passages'], scope, tolerance)
                if selected and inventory['passages']:
                    raise MeasurementSelectionError('regional passages belong to multiple members',
                        details={'reason': 'ambiguous_pair', 'stage': 'hole_ownership'})
                for i in selected:
                    key = (index, i)
                    if key not in self._installed_passages:
                        local = coverage['passages'][i]
                        value, proof = _through_passage(self.shape, local, tolerance, self.exterior[0])
                        self._installed_passages[key] = dict(local, through=value, through_evidence=proof)
                    inventory['selected_indices'].append([index, i])
                    inventory['passages'].append(self._installed_passages[key])
        else:
            coverage = self.coverage
            indices = hole_populations.passage_indices(coverage['passages'], scope, tolerance)
            inventory = dict(schema_version='hole-inventory.v2', complete=False, coverage=coverage,
                             selected_indices=indices, passages=[coverage['passages'][i] for i in indices])
            details['hole_inventory'] = inventory
            self._verify_member(coverage, check)
        complete = dict(inventory, complete=True)
        try:
            hole_populations.verify_inventory_coverage(complete, tolerance, check=check)
        except ValueError as exc:
            raise MeasurementCoverageError(str(exc)) from exc
        details.update(hole_inventory=complete, hole_inventory_sha256=hole_populations.digest(complete))
        return complete

    def _verify_member(self, coverage, check):
        try:
            hole_populations.verify_hole_coverage(coverage, self.tolerance, check=check)
        except ValueError as exc:
            raise MeasurementCoverageError(str(exc)) from exc


def measure_checks(shape, checks, *, acceptance_version='engineering-acceptance.v1',
                   comparison_policy_id=None, binding_context=None, acceptance_digest=None, artifact_sha256=None,
                   bound_shapes=None, baseline_shape=None):
    import cadquery as cq
    from OCP.Precision import Precision

    tolerance = float(Precision.Confusion_s())
    evidence = []
    geometry_cache = {}
    population_cache = {}
    assembly_cache = {}
    feature_cache = {}
    on_projection = any((c.get('pattern') or {}).get('on_projection') for c in checks)
    radial = any((c.get('pattern') or {}).get('layout') == 'radial' for c in checks)
    grouped_checks = [c for c in checks if c.get('hole_group')]
    if grouped_checks:
        pools = hole_populations.population_pools(grouped_checks)
    source_shape = shape
    for check in checks:
        shape = source_shape
        native_binding = None
        row = {'check_id':check['check_id'], 'outcome':'indeterminate',
               'method':'final_step_brep', 'measured':[], 'issues':[],
               'details':{'numerical_tolerance_mm':tolerance}}
        kind = check['kind']; scope = check.get('scope') or {}
        shape_id=(scope.get('object_ref') or {}).get('feature_id')
        component_region = scope.get('component_region')
        origin = None
        try:
            if acceptance_version not in {'engineering-acceptance.v1', 'engineering-acceptance.v2'}:
                raise ValueError('unsupported acceptance version')
            frame=scope.get('frame','world')
            if component_region:
                if acceptance_version != 'engineering-acceptance.v2' or frame != 'world' or scope.get('object_ref'):
                    raise MeasurementSelectionError('component region lacks explicit world authority')
                shape, row['details']['component_selection'] = _select_component(source_shape, component_region, tolerance)
            if frame=='selected_object':
                reference=scope.get('object_ref') or {}
                selected=(bound_shapes or {}).get(reference.get('feature_id'))
                if not selected or selected.get('status')!='bound':
                    raise MeasurementSelectionError('selected object has no verified current native/STEP correspondence',
                        details={'reason':(selected or {}).get('reason','object_authority_missing'),'stage':'object_binding'})
                native_binding=selected['proof']
                if native_binding['reference']!=reference:
                    raise MeasurementSelectionError('selected measurement object authority differs')
                shape=selected['local_shape']
            elif frame!='world':
                bounds=_geometric_bounds(shape)
                origin=(bounds[:3] if frame=='bounds_min'
                        else tuple((lo+hi)/2 for lo,hi in zip(bounds[:3],bounds[3:])))
                scope = translated_scope(scope, origin)
                row['details']['resolved_frame_origin_mm']=origin
            if kind in {'overall_dimension', 'solid_count', 'volume', 'feature_pattern'}:
                if scope.get('point_mm') is not None or scope.get('centers_mm'):
                    raise MeasurementSelectionError('point selectors cannot identify an entire component')
                if scope.get('region_min_mm') is not None:
                    if component_region:
                        raise MeasurementSelectionError('conflicting component and region selectors')
                    region = {'min_mm': scope['region_min_mm'], 'max_mm': scope['region_max_mm']}
                    shape, row['details']['component_selection'] = _select_component(shape, region, tolerance)
            if 'component_selection' in row['details']:
                shape_id = ('member', row['details']['component_selection']['solid_index'])
            geometry = geometry_cache.setdefault(shape_id, _MeasuredShape(shape, tolerance))
            if kind == 'feature_pattern':
                features = feature_cache.setdefault(shape_id, {})
                try:
                    from surface_inventory import surface_inventory, bore_inventory
                    from feature_patterns import pattern_matches
                except ImportError:
                    from sandbox.surface_inventory import surface_inventory, bore_inventory
                    from app.contracts.feature_patterns import pattern_matches
                pattern = check['pattern']
                feature = pattern['feature']
                if feature == 'pocket':
                    try:
                        from rectangular_assembly import pocket_inventory
                    except ImportError:
                        from sandbox.rectangular_assembly import pocket_inventory
                    frame = pattern.get('pocket_frame')
                    feature = ('pocket', tuple(frame['normal']), tuple(frame['x_axis'])) if frame else ('pocket',)
                    if feature not in features:
                        features[feature] = pocket_inventory(shape, tolerance, frame)
                elif (feature != 'bore' or on_projection) and 'projection' not in features:
                    features.update(surface_inventory(shape, tolerance, radial=radial))
                if feature == 'bore' and 'bore' not in features:
                    features['bore'] = bore_inventory(shape, geometry.passages, tolerance,
                        geometry.exterior[0] if geometry.passages else None, _through_passage,
                        projections=features.get('projection') if on_projection else None)
                facts = features[feature]
                row['method'] = 'analytic_surface_inventory'
                row['details']['observations'] = facts
                matched = pattern_matches(pattern, facts, tolerance)
                if matched is None:
                    row['issues'].append('incomplete_feature_measurement')
                    row['details']['cad_source_repair_allowed'] = False
                else:
                    row['measured'] = [int(matched)]
            elif kind.startswith('assembly_'):
                if shape_id not in assembly_cache:
                    try:
                        try:
                            from rectangular_assembly import measure_rectangular_assembly
                        except ImportError:
                            from sandbox.rectangular_assembly import measure_rectangular_assembly
                        assembly_cache[shape_id] = measure_rectangular_assembly(shape, tolerance)
                    except Exception as exc:
                        assembly_cache[shape_id] = exc
                certificate = assembly_cache[shape_id]
                if isinstance(certificate, Exception):
                    raise certificate
                row['method'] = 'complete_rectangular_assembly_material_and_void_inventory'
                measurement = scope['assembly_measurement']
                if measurement not in certificate['values']:
                    raise MeasurementSelectionError(f'no measured assembly feature for {measurement}')
                row['measured'] = certificate['values'][measurement]
                row['details']['rectangular_assembly'] = certificate
            elif kind in {'square_mouth', 'square_mouth_width', 'sealed_cavity'}:
                rim, lengths, bounds = _square_rim(shape, tolerance)
                if max(lengths)-min(lengths) > tolerance:
                    raise MeasurementSelectionError('inner rim sides are unequal')
                row['details']['inner_edge_lengths_mm'] = lengths
                if kind != 'sealed_cavity':
                    row.update(measured=lengths if kind == 'square_mouth_width' else [1],
                               method='top_inner_wire_four_orthogonal_sides')
                else:
                    row.update(measured=[_sealed_cavity(shape, rim, bounds, tolerance)],
                               method='capped_inner_rim_cavity_exterior_connectivity')
            elif kind in {'mounting_plate_gauge', 'base_mount_hole_count', 'base_pitch_short', 'base_pitch_long', 'motor_axis_height'}:
                if len(shape.Solids()) != 1:
                    raise MeasurementSelectionError('bracket measurements require one manufactured solid')
                passages = geometry.passages
                bottom = _geometric_bounds(shape)[2]
                base_holes = [h for h in passages if h['complete'] and abs(h['axis'][2]-1) <= tolerance
                              and abs(h['start']-bottom) <= tolerance]
                if kind == 'base_mount_hole_count':
                    row.update(measured=[len(base_holes)], method='cylindrical_openings_at_bottom_datum')
                elif kind.startswith('base_pitch_'):
                    pitches = _rectangle_pitches([h['origin'] for h in base_holes], tolerance)
                    row.update(measured=[pitches[0 if kind == 'base_pitch_short' else 1]],
                               method='four_base_bore_centres_rectangular_pitch')
                else:
                    horizontal = [h for h in passages if h['complete'] and abs(h['axis'][2]) <= tolerance]
                    if not base_holes or not horizontal:
                        raise MeasurementSelectionError('missing bores on one of the two mounting planes')
                    if kind == 'motor_axis_height':
                        if len(horizontal) != 5:
                            raise MeasurementSelectionError('expected a pilot and four motor mounting bores')
                        *screws, pilot = sorted(horizontal, key=lambda h: h['diameter'])
                        p,q = _rectangle_pitches([h['origin'] for h in screws], tolerance)
                        centre = [sum(h['origin'][i] for h in screws)/4 for i in range(3)]
                        if (abs(p-q) > tolerance or math.dist(centre,pilot['origin']) > tolerance
                                or screws[-1]['diameter']-screws[0]['diameter'] > tolerance
                                or pilot['diameter']-screws[-1]['diameter'] <= tolerance
                                or any(math.dist(h['axis'],pilot['axis']) > tolerance or
                                       abs(h['start']-pilot['start']) > tolerance for h in screws)):
                            raise MeasurementSelectionError('no unique central pilot on a square mounting pattern')
                        row.update(measured=[centre[2]-bottom],method='central_pilot_axis_height_above_base')
                    else:
                        gauges = []
                        for hole in base_holes + horizontal:
                            if abs(hole['depth']-hole['shaft_length']) > tolerance:
                                raise MeasurementSelectionError('stepped holes cannot establish plate thickness')
                            through, _ = _through_passage(shape, hole, tolerance, geometry.exterior[0])
                            if not through:
                                raise MeasurementSelectionError('blind holes cannot establish plate thickness')
                            gauges.append(hole['shaft_length'])
                        row.update(measured=gauges, method='straight_bore_gauges_on_both_mounting_plates')
            elif kind == 'bounding_box':
                if not component_region:
                    raise MeasurementSelectionError('bounding box requires source-authorized component region')
                bounds = _geometric_bounds(shape)
                expected = [*component_region['min_mm'], *component_region['max_mm']]
                row['method'] = 'whole_component_brep_bounds_residual'
                row['measured'] = [abs(a-b) for a,b in zip(bounds,expected)]
                row['details']['bounds_mm'] = list(bounds)
            elif kind == 'surface_clearance':
                distance, details = _surface_clearance(shape, scope, tolerance)
                row['measured'] = [distance]
                row['method'] = 'occt_trimmed_face_global_minimum_distance'
                row['details'].update(details)
            elif kind == 'planar_gap':
                distance, details = _planar_gap(shape, scope, tolerance)
                row['measured'] = [distance]
                row['method'] = 'occt_unique_planar_gap_and_empty_normal_prism'
                row['details'].update(details)
            elif kind == 'solid_count':
                row['method'] = 'brep_solid_count'
                row['measured'] = [len(shape.Solids())]
            elif kind == 'void_connected':
                lo=scope['region_min_mm'];hi=scope['region_max_mm']
                box=cq.Solid.makeBox(*(b-a for a,b in zip(lo,hi)),pnt=cq.Vector(*lo))
                void, partition = _air_partition(box, shape, tolerance, 'void_partition')
                components = void.Solids() if void is not None else []
                membership = []
                for xyz in scope['centers_mm']:
                    point=cq.Vector(*xyz)
                    if not all(a+tolerance<v<b-tolerance for a,v,b in zip(lo,xyz,hi)):
                        raise MeasurementSelectionError('connectivity probe must be strictly inside its region',
                            details={'reason':'probe_outside_region','stage':'void_selection'})
                    vertex=cq.Vertex.makeVertex(*xyz)
                    matches=[i for i,s in enumerate(components) if s.isInside(point,tolerance)
                        and all(f.distance(vertex)>tolerance for f in s.Faces())]
                    if len(matches)!=1:
                        raise MeasurementSelectionError('connectivity probe is not uniquely inside a void',
                            details={'reason':'void_probe_unbound','stage':'void_selection'})
                    membership.append(matches[0])
                row['method']='connected_brep_void_components_in_explicit_region'
                row['details']['region_mm']=[lo,hi]
                row['details']['probe_components']=membership
                row['details']['void_partition']=partition
                row['measured']=[int(len(set(membership))==1)]
            elif kind == 'interference_volume':
                if scope.get('component_pair'):
                    (left, a), (right, b) = [_select_component(source_shape, region, tolerance)
                                             for region in scope['component_pair']]
                    if a['solid_index'] == b['solid_index']:
                        raise MeasurementSelectionError('both selectors resolved to the same solid')
                    row['details']['component_pair'] = [a, b]
                    row['method'] = 'occt_component_intersection'
                else:
                    lo, hi = scope['region_min_mm'], scope['region_max_mm']
                    left = shape
                    right = cq.Solid.makeBox(*(b-a for a,b in zip(lo, hi)), cq.Vector(*lo))
                    row['method'] = 'occt_frozen_volume_intersection'
                collision = _measurement_common(left.copy(), right.copy(), 'mating_volume')
                overlap = sum(abs(s.Volume()) for s in collision.Solids()) if collision is not None else 0.
                row['measured'] = [overlap]
                row['details']['intersection_mm3'] = overlap
                row['details']['numerical_tolerance_mm3'] = 0.
            elif kind == 'unchanged_material':
                if baseline_shape is None or not baseline_shape.isValid() or not baseline_shape.Solids():
                    raise MeasurementSelectionError('no verified base STEP for material comparison')
                edit = scope.get('allowed_change')
                setback = scope.get('outer_chamfer_mm')
                restore = scope.get('restore_revision_id')
                before, after = baseline_shape.copy(), shape.copy()
                if restore and binding_context['baseline_step']['revision_id'] != restore:
                    raise MeasurementSelectionError('restore target differs from the frozen prior revision')
                if setback is not None:
                    before, edges = _outer_chamfer_reference(before, setback, tolerance)
                region = None
                if edit and 'radius_mm' in edit:
                    start, end = cq.Vector(*edit['start_mm']), cq.Vector(*edit['end_mm'])
                    region = cq.Solid.makeCylinder(edit['radius_mm'], (end-start).Length, start, end-start)
                elif not restore and (edit or setback is None):
                    lo, hi = (edit['min_mm'], edit['max_mm']) if edit else (scope['region_min_mm'], scope['region_max_mm'])
                    region = cq.Solid.makeBox(*(b-a for a,b in zip(lo, hi)), cq.Vector(*lo))
                base = list(_protected_members(before, region, 'protected_base', outside=bool(edit)))
                result = list(_protected_members(after, region if setback is None else None,
                                                 'protected_candidate', outside=bool(edit)))
                if not base and (not edit or setback is not None):
                    raise MeasurementSelectionError('protected region contains no base material')
                removed = _difference_volume(base, result, 'removed_material')
                added = _difference_volume(result, base, 'added_material')
                row['method'] = ('occt_restored_material_symmetric_difference' if restore else
                                 'occt_outer_chamfer_symmetric_difference' if setback is not None else
                                 'occt_outside_edit_symmetric_difference' if edit else 'occt_regional_symmetric_difference')
                row['measured'] = [removed + added]
                row['details']['material_difference'] = {
                    'baseline': binding_context['baseline_step'], 'base_mm3': sum(abs(s.Volume()) for s in base),
                    **({'outer_chamfer_mm': setback, 'baseline_edges': edges} if setback is not None else {}),
                    'removed_mm3': removed, 'added_mm3': added}
                row['details']['numerical_tolerance_mm3'] = 0.
            elif kind == 'volume':
                row['method'] = 'brep_material_volume'
                row['measured'] = [sum(s.Volume() for s in shape.Solids())]
                # OCCT linear precision propagated through the measured surface
                # area gives a first-order volume uncertainty, in mm³.
                row['details']['numerical_tolerance_mm3'] = shape.Area()*tolerance
            elif kind == 'overall_dimension':
                axis = _unit(scope['axis'])
                # Rotate the explicit measurement axis to Z before measuring;
                # orientation must not be inferred by sorting three dimensions.
                z = cq.Vector(0,0,1); direction = cq.Vector(*axis)
                cross = direction.cross(z)
                transformed = shape
                if cross.Length > tolerance:
                    angle = math.degrees(math.acos(max(-1,min(1,_dot(axis,(0,0,1))))))
                    transformed = shape.rotate((0,0,0),cross.toTuple(),angle)
                row['method'] = 'brep_extent_on_explicit_axis'
                bounds = _geometric_bounds(transformed)
                row['measured'] = [bounds[5]-bounds[2]]
                # AddOptimal uses Confusion for each extremum. A span is the
                # difference of two extrema; propagate both numerical errors.
                row['details']['numerical_tolerance_mm'] = 2*tolerance + sum(
                    math.ulp(v) for v in (bounds[2],bounds[5],bounds[5]-bounds[2]))
                row['details']['bounds_method'] = 'occt_add_optimal_without_triangulation_or_shape_tolerance_padding'
            elif kind == 'fillet_radius' or kind.startswith(('rectangular_opening_', 'semicircular_cut_', 'notched_tube_')):
                try:
                    from machined_features import measure_machined_feature
                except ModuleNotFoundError:
                    from sandbox.machined_features import measure_machined_feature
                row['measured'], row['details']['machined_feature'] = measure_machined_feature(shape, check, tolerance)
                row['method'] = 'complete_machined_solid_reconstruction'
            elif kind.startswith(('annular_segment_', 'solid_segment_')):
                try:
                    from material_measurements import annular_segment_dimensions
                except ModuleNotFoundError:
                    from sandbox.material_measurements import annular_segment_dimensions
                solid = kind.startswith('solid_segment_')
                dimensions,certificate=annular_segment_dimensions(shape,scope,tolerance,solid=solid)
                row['measured']=[dimensions[kind.rsplit('_',1)[1]]]
                row['method']='complete_observed_solid_segment_material' if solid else 'complete_observed_annular_segment_material'
                row['details']['solid_segment' if solid else 'annular_segment']=certificate
            elif kind.startswith(('cylinder_', 'sphere_', 'cube_')):
                try:
                    from material_measurements import primitive_dimensions
                except ModuleNotFoundError:
                    from sandbox.material_measurements import primitive_dimensions
                primitive, quantity = kind.split('_', 1)
                dimensions, certificate = primitive_dimensions(shape, primitive, tolerance)
                if scope.get('axis') is not None and primitive == 'cylinder' and abs(abs(
                        _dot(_unit(scope['axis']), certificate['geometry']['axis']))-1) > 1e-10:
                    raise MeasurementSelectionError('requested axis does not match the complete material cylinder')
                row['measured'] = [1.] if quantity == 'shape' else [dimensions[quantity]]
                row['method'] = 'complete_material_primitive_boundary'
                row['details']['material_primitive'] = certificate
            elif kind.startswith('hole_'):
                row['method'] = 'concave_cylindrical_passages'
                row['details']['scope'] = 'complete cylindrical passages only'
                inventory = geometry.inventory(check, scope, geometry_cache, row['details'])
                holes = inventory['passages']
                if check.get('hole_group'):
                    pool_id = hole_populations.digest(check.get('scope') or {})
                    if pool_id not in population_cache:
                        evaluation = hole_populations.compare_hole_populations(pools[pool_id], inventory, tolerance,
                                                              policy_id=comparison_policy_id)
                        population_cache[pool_id] = inventory, evaluation
                    inventory, evaluation = population_cache[pool_id]
                    row['method'] = 'certified_hole_inventory_quantified_partition'
                    row['measured'] = hole_populations.inventory_values(check, inventory)
                    row['outcome'] = evaluation['outcome']
                    row['details'].update(hole_inventory=inventory, population_evaluation=evaluation,
                        hole_inventory_sha256=evaluation['inventory_sha256'],
                        population_evaluation_sha256=hole_populations.digest(evaluation), feature_count=evaluation['feature_count'],
                        comparison=check['comparison'], comparison_policy_id=comparison_policy_id,
                        numerical_tolerance=tolerance, verification_scope='cad_geometry')
                    if evaluation['outcome'] == 'failed':
                        row['issues'].append('hole_population_constraints_unsatisfied')
                elif kind == 'hole_count':
                    row['measured'] = [len(holes)]
                elif kind == 'hole_through':
                    row['details']['feature_count'] = len(holes)
                    row['method'] = 'complete_shaft_and_exterior_connected_end_sections'
                    if not holes:
                        row['outcome'] = 'failed';row['issues'].append('no_matching_cylindrical_passage')
                    else:
                        row['details']['exterior_void'] = geometry.exterior[1]
                        row['measured'] = [hole['through'] for hole in holes]
                        row['details']['passages'] = [hole['through_evidence'] for hole in holes]
                elif kind in {'hole_diameter','hole_depth'}:
                    row['details']['feature_count'] = len(holes)
                    if not holes:
                        row['outcome'] = 'failed';row['issues'].append('no_matching_cylindrical_passage')
                    else:
                        quantity = (('largest_section_diameter' if scope.get('hole_diameter_mode')=='largest_section' else 'diameter') if kind=='hole_diameter' else
                                    'shaft_length' if scope.get('hole_depth_mode')=='shaft_length' else 'depth')
                        row['measured'] = [h[quantity] for h in holes]
                        row['details']['quantity'] = quantity
                elif kind == 'hole_position':
                    row['details']['feature_count'] = len(holes)
                    row['method'] = 'hole_axes_transverse_locations'
                    if len(holes) != len(scope['centers_mm']):
                        row['outcome']='failed';row['issues'].append('hole_position_count_mismatch')
                    else:
                        row['measured'] = hole_populations.position_residuals(scope, holes)
            elif kind == 'wall_thickness':
                mode = scope.get('wall_mode','continuous_normal')
                if mode in {'side_walls', 'cavity_floor'}:
                    try:
                        from material_measurements import cavity_wall_thickness
                    except ModuleNotFoundError:
                        from sandbox.material_measurements import cavity_wall_thickness
                    row['measured'], certificate = cavity_wall_thickness(shape, mode, tolerance)
                    row['method'] = 'complete_cavity_boundary_and_opposed_material_layers'
                    row['details']['cavity_walls'] = certificate
                elif mode == 'surface_normal' and scope.get('point_mm') is not None:
                    point=cq.Vector(*scope['point_mm']);vertex=cq.Vertex.makeVertex(*scope['point_mm'])
                    faces=[f for f in shape.Faces() if f.distance(vertex)<=tolerance]
                    if len(faces) == 1 and faces[0].geomType() != 'PLANE':
                        owners = [s for s in shape.Solids()
                                  if any(f.wrapped.IsSame(faces[0].wrapped) for f in s.Faces())]
                        if len(owners) != 1:
                            raise ValueError('selected face has no unique solid owner')
                        try:
                            depth, details, _ = _closed_offset_wall(owners[0], faces[0], tolerance)
                            row['method'] = 'analytic_normal_offset_and_whole_material_layer'
                        except ValueError:
                            depth, details, _ = _general_normal_wall(owners[0], faces[0], point, tolerance)
                            row['method'] = 'whole_curved_face_offset_boundary_and_material_layer'
                        row['measured'] = [depth]
                        row['details'].update(details)
                    elif len(faces)!=1:
                        raise ValueError('surface-normal certificate requires a point inside one planar face')
                    else:
                        _planar_normal_wall(shape, faces[0], point, tolerance, row)
                elif mode == 'continuous_normal':
                    if any(scope.get(key) is not None for key in ('region_min_mm','region_max_mm','point_mm')) or scope.get('centers_mm'):
                        raise ValueError('whole-part normal thickness cannot silently apply a restricted measurement scope')
                    row['measured'], details = _continuous_normal_wall(shape,tolerance)
                    row['method']='whole_part_certified_normal_layer_coverage'
                    row['details'].update(details)
                elif mode == 'local_probe' and scope.get('point_mm') is not None and scope.get('axis'):
                    point=cq.Vector(*scope['point_mm']);axis=cq.Vector(*_unit(scope['axis']))
                    if not shape.isInside(point,tolerance):
                        row['issues'].append('wall_probe_is_not_inside_material')
                    else:
                        reach=shape.BoundingBox().DiagonalLength+_distance(point.toTuple(),shape.Center().toTuple())
                        line=cq.Edge.makeLine(point-axis*reach,point+axis*reach)
                        intervals=shape.intersect(line).Edges()
                        for edge in intervals:
                            a=(edge.startPoint()-point).dot(axis);b=(edge.endPoint()-point).dot(axis)
                            if min(a,b)-tolerance<=0<=max(a,b)+tolerance:
                                row['measured'].append(abs(b-a))
                        row['method']='material_interval_at_explicit_probe'
                        row['details']['scope']='local probe only; not a whole-surface certificate'
                elif mode == 'radial':
                    from OCP.BRepAdaptor import BRepAdaptor_Surface
                    holes=_scope_passages(geometry.passages,scope,tolerance)
                    for hole in holes:
                        candidates=[]
                        for face in shape.Faces():
                            if face.geomType()!='CYLINDER':continue
                            surface=BRepAdaptor_Surface(face.wrapped,True);cyl=surface.Cylinder()
                            axis=_unit(cyl.Axis().Direction().Coord())
                            if abs(abs(_dot(axis,hole['axis']))-1)>tolerance:continue
                            if _distance(_axis_point(cyl.Location().Coord(),hole['axis']),hole['origin'])>tolerance:continue
                            u=(surface.FirstUParameter()+surface.LastUParameter())/2
                            point=surface.Value(u,(surface.FirstVParameter()+surface.LastVParameter())/2).Coord()
                            radial=_sub(_axis_point(point,hole['axis']),hole['origin'])
                            if _dot(face.normalAt(cq.Vector(*point)).toTuple(),radial)<=0:continue
                            ends=sorted(_dot(surface.Value(u,v).Coord(),hole['axis']) for v in
                                        [surface.FirstVParameter(),surface.LastVParameter()])
                            if ends[0]>hole['start']+tolerance or ends[1]<hole['end']-tolerance:continue
                            if abs(surface.LastUParameter()-surface.FirstUParameter()-2*math.pi)>tolerance:continue
                            if hole['complete'] and all(s['radius'] is not None for s in hole['segments']) and len({round(s['radius']/tolerance) for s in hole['segments']})==1:
                                thickness=cyl.Radius()-hole['diameter']/2
                                if thickness<=tolerance:continue
                                start=cq.Vector(*(o+a*hole['start'] for o,a in zip(hole['origin'],hole['axis'])))
                                direction=cq.Vector(*hole['axis'])
                                height=hole['end']-hole['start']
                                layer=cq.Solid.makeCylinder(cyl.Radius(),height,start,direction).cut(
                                    cq.Solid.makeCylinder(hole['diameter']/2,height,start,direction))
                                missing=layer.cut(shape)
                                if not layer.isValid() or len(layer.Solids())!=1 or not missing.isValid():
                                    raise ValueError('radial material-layer Boolean is invalid')
                                volume_error=layer.Area()*tolerance
                                missing_volume=sum(abs(s.Volume()) for s in missing.Solids())
                                if missing_volume>volume_error:
                                    row['issues'].append('radial_wall_material_missing')
                                candidates.append((thickness,{'missing_material_mm3':missing_volume,
                                    'boolean_volume_tolerance_mm3':volume_error,
                                    'axial_interval_mm':[hole['start'],hole['end']]}))
                        if len(candidates)==1:
                            thickness,certificate=candidates[0]
                            row['measured'].append(thickness)
                            row['details'].setdefault('material_layers',[]).append(certificate)
                        else:row['issues'].append('radial_wall_boundary_ambiguous_or_incomplete')
                    row['method']='coaxial_cylinders_and_complete_radial_material_layer'
                    row['details']['scope']='radial cylindrical side wall; excludes end caps'
                else:
                    row['issues'].append('continuous_normal_wall_not_certified_by_analytic_measurements')
            else:
                row['issues'].append('measurement_kind_not_supported')
            cardinality_failure = (row['outcome'] == 'failed' and row['details'].get('feature_count') is not None
                and row['issues'] in [['no_matching_cylindrical_passage'], ['hole_position_count_mismatch']])
            if not row['details'].get('population_evaluation') and ((row['measured'] and not row['issues'])
                    or (acceptance_version == 'engineering-acceptance.v2' and cardinality_failure)):
                if acceptance_version == 'engineering-acceptance.v2':
                    try:
                        from acceptance_comparison import compare_feature_measurement
                    except ImportError:
                        from app.contracts.acceptance_comparison import compare_feature_measurement
                    compared = compare_feature_measurement(check, row['measured'],
                        row['details']['numerical_tolerance_mm3' if check['comparison']['unit'] == 'mm3' else 'numerical_tolerance_mm'],
                        feature_count=row['details'].get('feature_count'),
                        policy_id=comparison_policy_id)
                    row['outcome'] = compared.pop('outcome')
                    row['details'].update(compared)
                else:
                    wanted = 0 if kind=='hole_position' else check['nominal']
                    allowed = 0 if kind in {'solid_count','hole_count','void_connected'} else (check.get('tolerance_mm') or 0)+row['details']['numerical_tolerance_mm']
                    if kind == 'volume':
                        allowed = (check.get('tolerance_mm3') or 0)+row['details']['numerical_tolerance_mm3']
                    row['outcome'] = 'passed' if all(abs(v-wanted)<=allowed for v in row['measured']) else 'failed'
            elif not row['issues'] and not row['details'].get('population_evaluation'):
                row['issues'].append('no_measurement_evidence')
        except Exception as exc:
            row.update(outcome='indeterminate', measured=[], issues=[f'measurement_error:{type(exc).__name__}:{exc}'])
            if isinstance(exc, MeasurementSelectionError):
                row['details'].update(error_code='acceptance_scope_invalid',
                                      repair_target='measurement_selection', cad_source_repair_allowed=False,
                                      **exc.details)
            elif isinstance(exc, MeasurementKernelError):
                row['details'].update(error_code='acceptance_measurement_failed',
                    repair_target='measurement_kernel', cad_source_repair_allowed=False, **exc.details)
            elif isinstance(exc, MeasurementCoverageError):
                row['details'].update(error_code='acceptance_inventory_incomplete',
                    reason='hole_inventory_incomplete', stage='hole_inventory_coverage',
                    repair_target='measurement_coverage', cad_source_repair_allowed=False)
        if binding_context is not None:
            row['details']['measurement_binding'] = bind_measurement_scope(check,
                acceptance_digest=acceptance_digest, context=binding_context, artifact_sha256=artifact_sha256,
                resolved_scope=scope, frame_origin=origin, evidence=row, native_binding=native_binding)
        evidence.append(row)
    return evidence
