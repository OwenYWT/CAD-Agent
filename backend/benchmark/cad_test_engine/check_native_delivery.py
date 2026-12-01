"""Runs with FreeCADCmd in an offline container; no generation or repair."""
import json
import math
from pathlib import Path
import FreeCAD as App
import Part
import Mesh
from native_delivery_selection import select_final_objects


def mesh_solid(mesh):
    surface = Part.Shape()
    surface.makeShapeFromMesh(mesh.Topology, 1e-6)
    solids = []
    for shell in surface.Shells:
        solid = Part.makeSolid(shell).removeSplitter()
        if solid.Volume < 0:
            solid.reverse()
        if not solid.isValid() or solid.Volume <= 0:
            raise ValueError("invalid STL solid")
        solids.append(solid)
    if not solids:
        raise ValueError("STL has no closed shells")
    depths = [sum(1 for outer in solids if outer is not inner
                  and outer.Volume > inner.Volume
                  and inner.cut(outer).Volume <= 1e-7) for inner in solids]
    regions = []
    for index, solid in enumerate(solids):
        if depths[index] % 2:
            continue
        region = solid
        for other_index, void in enumerate(solids):
            if depths[other_index] == depths[index] + 1 and void.cut(solid).Volume <= 1e-7:
                region = region.cut(void)
        regions.append(region)
    return Part.makeCompound(regions)


def mesh_surface_samples(mesh):
    vertices = []
    centroids = []
    for facet in mesh.Facets:
        points = [App.Vector(*point) for point in facet.Points]
        vertices.extend(points)
        centroids.append((points[0] + points[1] + points[2]) / 3.0)
    return vertices + centroids


def shape_surface_samples(shape, deflection):
    vertices, triangles = shape.tessellate(deflection)
    points = [App.Vector(point) for point in vertices]
    samples = list(points)
    for first, second, third in triangles:
        samples.append((points[first] + points[second] + points[third]) / 3.0)
    return samples


def maximum_surface_deviation(samples, target):
    if not samples:
        raise ValueError("surface comparison has no samples")
    return max(Part.Vertex(point).distToShape(target)[0] for point in samples)


result = {"passed": False, "freecad_version": App.Version()}
document = None
try:
    inputs = json.loads(Path("/out/delivery-inputs.json").read_text(encoding="utf-8"))
    document = App.openDocument("/input/" + inputs["fcstd"])
    document.recompute()
    objects = select_final_objects(document.Objects)
    if not objects:
        raise ValueError("no final native solids")
    native = Part.makeCompound([obj.Shape for obj in objects])
    step = Part.read("/input/" + inputs["step"])
    mesh = Mesh.Mesh("/input/" + inputs["stl"])
    if not native.isValid() or not step.isValid() or not native.Solids or not step.Solids:
        raise ValueError("invalid native or STEP solids")
    step_surface = Part.makeCompound(step.Faces)
    if step_surface.isNull():
        raise ValueError("STEP has no boundary faces")
    if any("Invalid" in str(obj.State) for obj in document.Objects):
        raise ValueError("document has invalid objects after recompute")
    difference = native.cut(step).Volume + step.cut(native).Volume
    tolerance = max(1e-6, step.Volume * 1e-5)
    bounds = step.BoundBox
    mesh_bounds = mesh.BoundBox
    lengths = (bounds.XLength, bounds.YLength, bounds.ZLength)
    mesh_bounds_ok = all(
        math.isfinite(getattr(mesh_bounds, axis + edge))
        and abs(getattr(bounds, axis + edge) - getattr(mesh_bounds, axis + edge))
        <= max(1e-4, length * 0.005)
        for axis, length in zip(("X", "Y", "Z"), lengths)
        for edge in ("Min", "Max")
    )
    mesh_closed = mesh.CountFacets > 0 and mesh.isSolid() and not mesh.hasNonManifolds()
    mesh_intersections = mesh.hasSelfIntersections() if mesh_closed else None
    mesh_tolerance = max(1e-5, step.Volume * 0.005)
    surface_tolerance = max(0.05, bounds.DiagonalLength * 0.001)
    stl_to_step_deviation = None
    step_to_stl_deviation = None
    mesh_matches = False
    if mesh_closed and not mesh_intersections and mesh_bounds_ok:
        mesh_shape = mesh_solid(mesh)
        mesh_surface = Part.Shape()
        mesh_surface.makeShapeFromMesh(mesh.Topology, 1e-6)
        stl_to_step_deviation = maximum_surface_deviation(mesh_surface_samples(mesh), step_surface)
        step_to_stl_deviation = maximum_surface_deviation(
            shape_surface_samples(step, surface_tolerance / 2), mesh_surface
        )
        mesh_matches = (
            mesh_shape.isValid() and len(mesh_shape.Solids) == len(step.Solids)
            and abs(mesh_shape.Volume - step.Volume) <= mesh_tolerance
            and math.isfinite(stl_to_step_deviation) and stl_to_step_deviation <= surface_tolerance
            and math.isfinite(step_to_stl_deviation) and step_to_stl_deviation <= surface_tolerance
        )
    result.update(
        passed=math.isfinite(difference) and difference <= tolerance
        and len(native.Solids) == len(step.Solids) and mesh_matches,
        native_solids=len(native.Solids), step_solids=len(step.Solids),
        symmetric_difference_volume_mm3=difference, tolerance_mm3=tolerance,
        stl_facets=mesh.CountFacets, stl_bounds_match=mesh_bounds_ok,
        stl_watertight=mesh_closed, stl_self_intersections=mesh_intersections,
        stl_geometry_match=mesh_matches, stl_tolerance_mm3=mesh_tolerance,
        stl_to_step_max_surface_deviation_mm=stl_to_step_deviation,
        step_to_stl_max_surface_deviation_mm=step_to_stl_deviation,
        stl_surface_tolerance_mm=surface_tolerance, native_objects=[obj.Name for obj in objects],
        limitation="STL equivalence uses bidirectional sampled surface distance and a 0.5% tessellation volume tolerance; native parameter editability is not certified.",
    )
except Exception as error:
    result["error"] = type(error).__name__ + ": " + str(error)
finally:
    if document:
        App.closeDocument(document.Name)
Path("/out/native-delivery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
print("CAD_EVAL_NATIVE_DELIVERY=" + str(result["passed"]))
raise SystemExit(0 if result["passed"] else 1)
