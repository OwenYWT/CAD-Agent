"""Stable identity of the requested measurements (also packaged in workers)."""
import hashlib
import json
import math


# Ordered original circle centres and independent SVG contour readback.
CUT_PROFILE_VERSION = 3


def contour_dimension_issues(measured, expected, bounds):
    """Compare numeric evidence identically in the worker and before sealing."""
    for name in ('side_short_mm', 'side_long_mm'):
        if name in expected and (measured.get(name) is None or abs(measured[name] - expected[name]) > .01):
            yield f'edge_length_mismatch:{name}'
    holes = measured.get('holes', ())
    if 'circle_count' in expected and len(holes) != expected['circle_count']:
        yield f'circle_count_mismatch:{len(holes)}'
    if 'inner_loop_count' in expected and measured.get('inner_loop_count') != expected['inner_loop_count']:
        yield f"inner_loop_count_mismatch:{measured.get('inner_loop_count')}"
    for index, hole in enumerate(holes, 1):
        for prop, actual in zip(('x', 'y', 'diameter'), hole):
            key = f'circle_{index}_{prop}'
            if key not in expected:
                continue
            if prop != 'diameter':
                if not bounds:
                    raise ValueError('Hole placement requires measured drawing bounds')
                actual -= (bounds[prop + '_min'] + bounds[prop + '_max']) / 2
            if abs(actual - expected[key]) > .01:
                yield f'circle_mismatch:{key}={actual:g}mm'


def is_whole_world_scope(scope):
    return (scope.get('frame', 'world') == 'world'
            and not any(scope.get(field) for field in ('object_ref', 'component_region', 'region_min_mm',
                        'region_max_mm', 'point_mm', 'centers_mm', 'assembly_measurement')))


def is_body_lid_stl(artifact_format, expected_count, acceptance):
    return (artifact_format == 'stl' and expected_count == 2
            and any(check.get('kind') == 'assembly_predicate'
                    and (check.get('scope') or {}).get('assembly_measurement') == 'body_lid_fit'
                    for check in (acceptance or {}).get('checks', ())))


def is_fused_assembly_preview(artifact_format, expected_count, step_count, acceptance, measurement_context):
    return (expected_count == step_count and (measurement_context or {}).get('modeling_backend') == 'cadquery'
            and is_body_lid_stl(artifact_format, expected_count, acceptance))


def geometry_request_digest(*, expected_dimensions_mm, dimension_tolerance,
                            expected_solid_count=None, acceptance=None, measurement_context=None):
    request = {
        "expected_dimensions_mm": expected_dimensions_mm,
        "dimension_tolerance": dimension_tolerance,
        "expected_solid_count": expected_solid_count,
        "acceptance": acceptance,
    }
    checks = (acceptance or {}).get("checks", ())
    if any(requires_component_selection(c) or c["kind"] == "feature_pattern" for c in checks):
        request["solid_measurement_version"] = 2
    if "cut_profile" in (measurement_context or {}).get("drawing_checks", ()):
        request["contour_measurement_version"] = CUT_PROFILE_VERSION
    if measurement_context is not None:
        request.update(schema_version='geometry-request.v2', measurement_context=measurement_context)
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def requires_component_selection(check):
    scope = check.get("scope") or {}
    return bool(scope.get("component_region")) or (
        check["kind"] in {"overall_dimension", "volume", "solid_count", "feature_pattern"}
        and scope.get("region_min_mm") is not None)


def verify_component_selection(check, row):
    """A prior whole-shape reading cannot certify a regional measurement."""
    if not requires_component_selection(check) or row.get("outcome") == "indeterminate":
        return
    scope = check["scope"]
    details = row.get("details") or {}
    proof = details.get("component_selection") or {}
    region = scope.get("component_region")
    if not region:
        region = {"min_mm": scope["region_min_mm"], "max_mm": scope["region_max_mm"]}
        if scope.get("frame") in {"bounds_min", "bounds_center"}:
            origin = details.get("resolved_frame_origin_mm")
            if not _finite_vector(origin, 3):
                raise ValueError("missing component reference frame")
            region = {k: [x + shift for x, shift in zip(point, origin)] for k, point in region.items()}
    bounds = proof.get("actual_bounds_mm")
    if (proof.get("method") != "unique_positive_volume_overlap"
            or proof.get("clipped") is not False or proof.get("selection_uses_nominal") is not False
            or type(proof.get("solid_index")) is not int or proof["solid_index"] < 0
            or proof.get("region") != region or not _finite_vector(bounds, 6)
            or any(lo >= hi or lo >= end or hi <= start for lo, hi, start, end in zip(
                bounds[:3], bounds[3:], region["min_mm"], region["max_mm"]))):
        raise ValueError("incomplete or mismatched component selection evidence")


def _finite_vector(values, size):
    return (isinstance(values, (list, tuple)) and len(values) == size
            and all(type(x) in (float, int) and math.isfinite(x) for x in values))
