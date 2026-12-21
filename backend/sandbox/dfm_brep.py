"""Measurements on real analytic B-rep faces, not triangle edge lengths.

Bridge span covers planar horizontal roofs in the supplied model's +Z build
orientation. Unsupported one-sided roofs are measured separately; curved
down-facing regions remain part of the mesh overhang check.
"""
from __future__ import annotations

import math


def measure_brep(shape) -> dict[str,float|int]:
    import cadquery as cq
    from OCP.BRepTools import BRepTools

    solids=shape.Solids()
    if not solids:
        raise ValueError("DFM requires a solid B-rep")
    faces=shape.Faces()
    if len(faces)>5000:
        raise ValueError("DFM analytic face limit exceeded")
    sizes=[];roof_spans=[];cantilever_area=0.0;roof_count=0
    bed=shape.BoundingBox().zmin

    def supported(point):
        return any(s.isInside(point,1e-6) for s in solids)

    for face in faces:
        kind=face.geomType()
        surface=face._geomAdaptor()
        if kind=="CYLINDER":
            sizes.append(2*surface.Cylinder().Radius())
        elif kind=="SPHERE":
            sizes.append(2*surface.Sphere().Radius())
        elif kind=="TORUS":
            sizes.append(2*surface.Torus().MinorRadius())
        elif kind=="PLANE":
            u0,u1,v0,v1=BRepTools.UVBounds_s(face.wrapped)
            sizes.extend(x for x in (abs(u1-u0),abs(v1-v0)) if x>1e-6)
        else:
            continue
        bounds=face.BoundingBox()
        if kind!="PLANE" or bounds.zmax-bounds.zmin>1e-6 or bounds.zmin<=bed+1e-5:
            continue
        if face.normalAt().z>-.999:
            continue
        roof_count+=1
        vertices=[v.toTuple() for v in face.Vertices()]
        directions={(1.0,0.0),(0.0,1.0)}
        for edge in face.Edges():
            if edge.geomType()=="LINE":
                vector=edge.endPoint()-edge.startPoint();length=math.hypot(vector.x,vector.y)
                if length>1e-6:
                    x,y=vector.x/length,vector.y/length
                    if x<0 or (abs(x)<1e-8 and y<0):x,y=-x,-y
                    directions.add((round(x,8),round(y,8)))
        if len(directions)>32:
            raise ValueError("DFM bridge direction limit exceeded")
        candidates=[]
        for dx,dy in sorted(directions):
            dots=[x*dx+y*dy for x,y,_ in vertices]
            crosses=[-x*dy+y*dx for x,y,_ in vertices]
            if not dots or max(crosses)-min(crosses)<1e-6:
                continue
            spans=[];unanchored=False
            for fraction in (0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9):
                cross=min(crosses)+(max(crosses)-min(crosses))*fraction
                def point(along,z):
                    return (dx*along-dy*cross,dy*along+dx*cross,z)
                line=cq.Edge.makeLine(cq.Vector(*point(min(dots)-1,bounds.zmin)),cq.Vector(*point(max(dots)+1,bounds.zmin)))
                for segment in face.intersect(line).Edges():
                    a,b=segment.startPoint(),segment.endPoint()
                    low,high=sorted((a.x*dx+a.y*dy,b.x*dx+b.y*dy))
                    if high-low<1e-6:continue
                    if supported(point(low-1e-4,bounds.zmin-1e-4)) and supported(point(high+1e-4,bounds.zmin-1e-4)):
                        spans.append(high-low)
                    else:
                        unanchored=True
            if spans and not unanchored:
                candidates.append(max(spans))
        if candidates:
            roof_spans.append(min(candidates))
        else:
            cantilever_area+=face.Area()
    measured={
        "horizontal_roof_count":roof_count,
        "bridge_span_mm":max(roof_spans,default=0.0),
        "unanchored_roof_area_mm2":cantilever_area,
    }
    if len(solids) > 1:
        # A sound individual solid can still occupy the same space as another.
        # Count each pair once. Surface contact contributes no volume.
        boxes = [s.BoundingBox() for s in solids]
        overlaps = []
        for i, left in enumerate(boxes):
            for j in range(i):
                right = boxes[j]
                if (left.xmin >= right.xmax or left.xmax <= right.xmin
                        or left.ymin >= right.ymax or left.ymax <= right.ymin
                        or left.zmin >= right.zmax or left.zmax <= right.zmin):
                    continue
                common = solids[i].intersect(solids[j])
                if common.isNull() or not common.isValid():
                    raise ValueError("DFM solid intersection could not be verified")
                volume = sum(abs(s.Volume()) for s in common.Solids())
                if volume > 0:
                    overlaps.append(volume)
        measured.update(overlapping_solid_pairs=len(overlaps), pairwise_overlap_mm3=sum(overlaps))
    positive=[float(size) for size in sizes if math.isfinite(size) and size>1e-6]
    if positive:
        measured["min_feature_size_mm"]=min(positive)
    return measured


def sample_wall_thickness(shape):
    """Sample the continuous material chord inward from a point on each face."""
    import cadquery as cq

    faces = shape.Faces()
    reach = shape.BoundingBox().DiagonalLength + 1.0
    samples = []
    stride = max(1, math.ceil(len(faces) / 50))
    for face in faces[::stride]:
        try:
            if face.geomType() == "PLANE":
                point = face.Center()
                normal = face.normalAt()
            else:
                u0, u1, v0, v1 = face.uvBounds()
                normal, point = face.normalAt((u0 + u1) / 2, (v0 + v1) / 2)
        except (RuntimeError, ValueError):
            continue  # A singular sample has no surface normal.
        # A face centre can lie in a hole or outside a trimmed curved patch.
        if face.distance(cq.Vertex.makeVertex(*point.toTuple())) > 1e-6:
            continue
        ray = cq.Edge.makeLine(point, point - normal * reach)
        adjacent = [
            edge.Length() for edge in shape.intersect(ray).Edges()
            if min((edge.startPoint() - point).Length, (edge.endPoint() - point).Length) <= 1e-6
        ]
        if len(adjacent) == 1:
            samples.append({
                "point": [round(value, 3) for value in point.toTuple()],
                "thickness": round(adjacent[0], 3),
            })
    return samples


def measure_cnc(shape):
    """Round bores and side-milled corners for the supplied world-Z setup."""
    try:
        from feature_verification import _cylindrical_voids
    except ModuleNotFoundError:
        from sandbox.feature_verification import _cylindrical_voids

    passages = _cylindrical_voids(shape, 1e-7)
    holes = [p for p in passages if p['complete']]
    metrics = {}
    if holes:
        metrics['min_hole_diameter_mm'] = min(h['diameter'] for h in holes)
        metrics['max_hole_depth_ratio'] = max(h['depth']/h['diameter'] for h in holes)
    corners = [(seg['radius'], seg['face_index']+1) for p in passages
               if not p['complete'] and abs(p['axis'][2]) > 1-1e-7
               for seg in p['segments'] if seg['radius'] is not None and seg['angular_span'] < 2*math.pi-1e-7]
    if corners:
        radius, index = min(corners)
        metrics.update(min_internal_radius_mm=radius, internal_radius_face_index=index)
    # A sharp reentrant edge also constrains the cutter. Convex outline and
    # drilled holes do not. Sample the two mixed quadrants at a manifold edge.
    for index, edge in enumerate(shape.Edges(), 1):
        if edge.geomType() != 'LINE' or abs(edge.tangentAt().z) < 1-1e-7:
            continue
        faces = edge.ancestors(shape, 'Face').Faces()
        if len(faces) != 2 or any(f.geomType() != 'PLANE' for f in faces):
            continue
        a, b = (f.normalAt() for f in faces)
        if abs(a.z) > 1e-7 or abs(b.z) > 1e-7 or abs(a.dot(b)) >= 1-1e-7:
            continue
        mid = edge.Center()
        offset = (a-b).normalized()*1e-4
        if all(any(s.isInside(point, 1e-7) for s in shape.Solids()) for point in (mid+offset, mid-offset)):
            metrics.pop('internal_radius_face_index', None)
            metrics.update(min_internal_radius_mm=0., internal_radius_edge_index=index)
            break
    return metrics
