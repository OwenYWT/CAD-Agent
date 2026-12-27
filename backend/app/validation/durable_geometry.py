"""Strict wire contract for geometry evidence returned by isolated MCAD workers."""
from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer
from app.contracts.acceptance import AcceptanceContract, AcceptanceMeasurements, acceptance_outcome
from app.contracts.acceptance_v2 import VersionedAcceptance
from app.contracts.geometry_request import CUT_PROFILE_VERSION, OCCT_CONFUSION_MM, contour_dimension_issues, is_fused_assembly_preview, verify_component_selection
from app.contracts.material_certificates import verify_material_certificate


class GeometryBounds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    x_min: float
    x_max: float
    y_min: float
    y_max: float
    z_min: float
    z_max: float


class CutMeasurements(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    profile_version: int | None = Field(default=None, ge=1, strict=True)
    svg_contours: int | None = Field(default=None, ge=1, strict=True)
    side_long_mm: float | None = Field(default=None, gt=0)
    side_short_mm: float | None = Field(default=None, gt=0)
    holes: tuple[tuple[float, float, float], ...]
    inner_loop_count: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_inventory(self):
        if self.inner_loop_count is not None and len(self.holes) > self.inner_loop_count:
            raise ValueError('Circular openings exceed the measured interior loops')
        return self


class GeometryArtifactEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str = Field(min_length=1, max_length=120)
    filename: str = Field(min_length=1, max_length=255)
    format: Literal["step", "stl", "dxf"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0)
    parseable: bool
    valid: bool
    solid_count: int | None = Field(default=None, ge=0)
    face_count: int | None = Field(default=None, ge=0)
    is_watertight: bool | None = None
    volume_mm3: float | None = Field(default=None, ge=0)
    bounds_mm: GeometryBounds | None = None
    dimensions_mm: tuple[float, ...] = ()
    drawing_dimensions_mm: tuple[float, float] | None = None
    view_dimensions_mm: dict[str, tuple[float, float]] = Field(default_factory=dict)
    svg_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cut_measurements: CutMeasurements | None = None
    max_dimension_error: float | None = Field(default=None, ge=0)
    issues: tuple[str, ...] = ()
    regenerated_preview: tuple[str, str] | None = None

    @model_validator(mode="after")
    def successful_artifact_has_measured_geometry(self):
        if self.valid and (not self.parseable or self.bounds_mm is None):
            raise ValueError("valid geometry requires parseable measured bounds")
        return self


class DurableGeometryReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["durable-geometry-report.v1"]
    outcome: Literal["passed", "failed", "indeterminate"]
    artifact_kind: Literal["solid", "profile"]
    expected_dimensions_mm: dict[str, float] = Field(default_factory=dict)
    dimension_tolerance: float = Field(ge=0, le=1)
    artifacts: tuple[GeometryArtifactEvidence, ...]
    issues: tuple[str, ...] = ()
    acceptance: AcceptanceMeasurements | None = None
    acceptance_contract: VersionedAcceptance | None = None
    drawing_checks: tuple[str, ...] = ()
    request_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        result = handler(self)
        for artifact in result['artifacts']:
            cut = artifact.get('cut_measurements')
            if cut:
                for key in ('profile_version', 'svg_contours'):
                    if cut.get(key) is None:
                        cut.pop(key, None)
            for name in ('regenerated_preview', 'drawing_dimensions_mm', 'view_dimensions_mm', 'svg_sha256', 'cut_measurements'):
                if not artifact.get(name):
                    artifact.pop(name, None)
        if self.acceptance is None:
            result.pop("acceptance", None)
        if self.acceptance_contract is None:
            result.pop("acceptance_contract", None)
        if not self.drawing_checks:
            result.pop('drawing_checks', None)
        if self.request_sha256 is None:
            result.pop("request_sha256", None)
        return result

    @model_validator(mode="after")
    def outcome_matches_artifact_evidence(self):
        if not self.artifacts:
            raise ValueError("geometry report requires artifact evidence")
        if self.outcome == "passed" and (
            self.issues or any(not item.valid for item in self.artifacts)
        ):
            raise ValueError("passed geometry cannot contain failed evidence")
        if self.outcome == "indeterminate" and all(
            item.parseable for item in self.artifacts
        ) and self.acceptance is None:
            raise ValueError("indeterminate geometry requires an unparseable artifact")
        return self

    def durable_evidence(self, *, runtime_provenance: dict | None) -> dict:
        return {
            **self.model_dump(mode="json"),
            "runtime_provenance": runtime_provenance,
        }


def verify_drawing_evidence(artifacts, *, svg_sha256, checks, dimensions):
    """Require the same measured drawing at validation and at candidate sealing."""
    if not svg_sha256 and 'cut_profile' not in checks:
        return
    drawings = [a for a in artifacts if a['format'] == 'dxf']
    if len(drawings) != 1:
        raise ValueError('Expected one measured DXF for the drawing')
    drawing = drawings[0]
    if svg_sha256 and drawing.get('svg_sha256') != svg_sha256:
        raise ValueError('SVG delivery differs from the visible geometry measured by the worker')
    if 'cut_profile' in checks:
        cut = CutMeasurements.model_validate(drawing.get('cut_measurements'))
        if cut.profile_version != CUT_PROFILE_VERSION or cut.inner_loop_count is None:
            raise ValueError('Cut profile requires current contour measurements')
        if svg_sha256 and cut.svg_contours != 1 + cut.inner_loop_count:
            raise ValueError('Delivered SVG has no matching closed contour inventory')
        bounds = GeometryBounds.model_validate(drawing['bounds_mm']).model_dump() if drawing.get('bounds_mm') else None
        issues = list(contour_dimension_issues(cut.model_dump(), dimensions, bounds))
        if issues:
            raise ValueError(', '.join(issues))
        if 'rectangular_outline' in checks and (cut.side_long_mm is None or cut.side_short_mm is None):
            raise ValueError('Missing rectangular cut profile measurements')


def _verify_pattern(check, row, *, bound):
    from app.contracts.feature_patterns import pattern_matches
    facts = row.details.get('observations')
    if bound:
        from app.contracts.measurement_binding import binding_digest
        proof = row.details['measurement_binding']['proof']['selection']
        if proof.get('observations_sha256') != binding_digest(facts):
            raise ValueError('observed surfaces differ from the bound geometry evidence')
    if not isinstance(facts, list):
        raise ValueError('feature verification requires measured STEP surfaces')
    if check['pattern']['feature'] == 'pocket' and row.details.get('numerical_tolerance_mm') != OCCT_CONFUSION_MM:
        raise ValueError('Pocket comparison requires OCCT linear precision')
    matched = pattern_matches(check['pattern'], facts, row.details['numerical_tolerance_mm'])
    if ((matched is None) != (row.outcome == 'indeterminate')
            or list(row.measured) != ([] if matched is None else [int(matched)])):
        raise ValueError('feature verification differs from measured STEP surfaces')


def verify_pocket_evidence(report, contract, *, revision_id, manifest_id, step_hashes):
    """Recheck previously staged reports before authorizing a new release."""
    from app.contracts.measurement_binding import verify_measurement_binding
    pockets = {c.check_id: c for c in contract.checks
               if c.kind == 'feature_pattern' and c.pattern.feature == 'pocket'}
    if not pockets:
        return
    measurements = AcceptanceMeasurements.model_validate(report.get('acceptance'))
    if acceptance_outcome(contract, measurements.evidence) != 'passed':
        raise ValueError('Incomplete pocket acceptance')
    context = dict(base_revision_id=str(revision_id), checkpoint_manifest_id=str(manifest_id),
                   artifact_sha256s=step_hashes)
    for row in measurements.evidence:
        if row.check_id not in pockets or row.outcome == 'indeterminate':
            continue
        check = pockets[row.check_id].model_dump(mode='json')
        binding = row.details.get('measurement_binding')
        verify_measurement_binding(binding, check=check, acceptance_digest=contract.digest(),
                                   context=context, artifact_sha256s=step_hashes)
        if binding['status'] != 'bound' or (row.outcome == 'passed') != (row.measured == (1.,)):
            raise ValueError('Unbound or inconsistent pocket evidence')
        _verify_pattern(check, row, bound=True)


def _verify_void_partition(check, row, step_count, *, bound):
    if row.outcome == 'indeterminate':
        return
    details = row.details
    proof = details.get('void_partition')
    scope = check['scope']
    if (not isinstance(proof, dict) or proof.get('schema_version') != 'void-partition.v1'
            or row.method != 'connected_brep_void_components_in_explicit_region'
            or details.get('numerical_tolerance_mm') != OCCT_CONFUSION_MM):
        raise ValueError('missing void partition evidence')
    expected = 1 if scope.get('component_region') else step_count
    count = proof.get('solid_count')
    if (type(count) is not int or count < 1
            or (not scope.get('object_ref') and count != expected)):
        raise ValueError('void partition differs from measured members')
    region = [scope['region_min_mm'], scope['region_max_mm']]
    if scope.get('frame') in ('bounds_min', 'bounds_center'):
        origin = details.get('resolved_frame_origin_mm')
        if not isinstance(origin, list) or len(origin) != 3:
            raise ValueError('void region has no coordinate origin')
        region = [[v + shift for v, shift in zip(point, origin)] for point in region]
    if region != details.get('region_mm'):
        raise ValueError('void partition changed its measurement region')
    material, area, volumes = (proof.get(k) for k in ('material_mm3', 'boundary_area_mm2', 'air_mm3'))
    error = proof.get('integration_error_mm3')
    volume = math.prod(b-a for a, b in zip(*region))
    if (not isinstance(volumes, list) or not volumes
            or any(type(v) not in (float, int) or not math.isfinite(v) for v in (material, area, error, *volumes))
            or area <= 0 or material < 0 or error < 0 or min(volumes) <= 0
            or abs(material + math.fsum(volumes) - volume) + error > OCCT_CONFUSION_MM * area):
        raise ValueError('invalid void partition volumes')
    probes = details.get('probe_components')
    if (not isinstance(probes, list) or len(probes) != len(scope['centers_mm'])
            or any(type(i) is not int or not 0 <= i < len(volumes) for i in probes)
            or list(row.measured) != [int(len(set(probes)) == 1)]):
        raise ValueError('void connectivity differs from probe membership')
    if bound:
        selection = details.get('measurement_binding', {}).get('proof', {}).get('selection', {})
        if any(selection.get(k) != details[k] for k in ('region_mm', 'void_partition', 'probe_components')):
            raise ValueError('void partition differs from bound probe evidence')


def _verify_hole_inventory(check, row, step_count, *, bound):
    from app.contracts.hole_populations import (
        digest, inventory_values, position_residuals, regional_assembly_scope, verify_inventory_coverage,
    )
    from app.contracts.measurement_binding import translated_scope
    inventory = row.details.get('hole_inventory') or {}
    regional = regional_assembly_scope(check.get('scope') or {})
    members = inventory.get('member_bounds_mm')
    if regional and (type(step_count) is not int or step_count < 1):
        raise ValueError('regional hole measurement lacks a STEP solid count')
    if inventory.get('schema_version') == 'hole-inventory.v3':
        if (not regional or not isinstance(members, list) or len(members) != step_count
                or row.details.get('numerical_tolerance_mm') != OCCT_CONFUSION_MM):
            raise ValueError('assembly hole inventory differs from STEP members or kernel precision')
    elif regional and step_count > 1:
        raise ValueError('missing assembly hole ownership evidence')
    # Counts use zero comparison tolerance. Coverage always uses kernel precision.
    verify_inventory_coverage(inventory, row.details.get('numerical_tolerance_mm'), check=check)
    identity = digest(inventory)
    if check['kind'] == 'hole_position':
        scope = check['scope']
        if scope.get('frame') in ('bounds_min', 'bounds_center'):
            scope = translated_scope(scope, row.details['resolved_frame_origin_mm'])
        measured = position_residuals(scope, inventory['passages'])
    else:
        measured = inventory_values(check, inventory)
    if (row.details.get('hole_inventory_sha256') != identity
            or list(row.measured) != measured
            or (check['kind'] != 'hole_count' and row.details.get('feature_count') != len(inventory['passages']))):
        raise ValueError('hole measurement differs from its independently certified inventory')
    if bound:
        selection = row.details.get('measurement_binding', {}).get('proof', {}).get('selection', {})
        if selection.get('hole_inventory_sha256') != identity:
            raise ValueError('hole coverage differs from its bound measurement evidence')


def _population_pools(acceptance):
    from app.contracts.hole_populations import population_pools
    return population_pools([c.model_dump(mode='json') for c in acceptance.checks if c.hole_group])


def _verify_comparison(acceptance, check, row, pools, seen_inventories, *, bound):
    from app.contracts.acceptance_comparison import compare_feature_measurement
    from app.contracts.hole_populations import compare_hole_populations, inventory_values, digest

    comparison = check['comparison']
    if check['kind'].startswith('hole_') or check['kind'] == 'void_connected':
        precision = OCCT_CONFUSION_MM if check.get('hole_group') or comparison['unit'] != 'count' else 0
        if row.details.get('numerical_tolerance') != precision:
            raise ValueError('spatial comparison differs from kernel precision')
    if (row.details.get('comparison_policy_id') != acceptance.comparison_policy_id
            or row.details.get('comparison') != comparison):
        raise ValueError('v2 geometry evidence omitted or changed its frozen comparison')
    if check.get('hole_group'):
        pool_id = digest(check.get('scope') or {})
        inventory = row.details.get('hole_inventory')
        result = compare_hole_populations(pools[pool_id], inventory or {},
            row.details['numerical_tolerance'], policy_id=acceptance.comparison_policy_id)
        if (result != row.details.get('population_evaluation') or result['outcome'] != row.outcome
                or list(row.measured) != inventory_values(check, inventory)
                or row.details.get('feature_count') != result['feature_count']
                or row.details.get('hole_inventory_sha256') != result['inventory_sha256']
                or row.details.get('population_evaluation_sha256') != digest(result)):
            raise ValueError('hole population evidence differs from the complete measured inventory')
        if pool_id in seen_inventories and seen_inventories[pool_id] != result:
            raise ValueError('one population scope must have one complete measured inventory')
        seen_inventories[pool_id] = result
        if bound:
            selection = row.details['measurement_binding']['proof']['selection']
            if any(selection.get(key) != row.details[key] for key in
                   ('hole_inventory_sha256', 'population_evaluation_sha256')):
                raise ValueError('hole population inventory differs from its bound measurement evidence')
        return
    result = compare_feature_measurement(check,
        row.measured, row.details['numerical_tolerance'], feature_count=row.details.get('feature_count'))
    if result['outcome'] != row.outcome:
        raise ValueError('v2 geometry outcome differs from measured values')
    if result.get('feature_failure') != row.details.get('feature_failure'):
        raise ValueError('v2 feature failure differs from measured cardinality')


def verify_spatial_review(report, contract, *, revision_id, manifest_id, step_hashes, native_hashes=()):
    """Revalidate assembly evidence at seal, including non-approvable previews."""
    from app.contracts.hole_populations import regional_assembly_scope
    from app.contracts.measurement_binding import verify_measurement_binding

    checks = {c.check_id: c.model_dump(mode='json') for c in contract.checks
              if c.kind == 'void_connected' or (c.kind.startswith('hole_')
                  and regional_assembly_scope(c.scope.model_dump(mode='json')))}
    if not checks:
        return
    measurements = AcceptanceMeasurements.model_validate(report.get('acceptance'))
    if (measurements.contract_sha256 != contract.digest()
            or acceptance_outcome(contract, measurements.evidence) != report['outcome']
            or {r.check_id for r in measurements.evidence} != {c.check_id for c in contract.checks}
            or len(measurements.evidence) != len(contract.checks)):
        raise ValueError('missing or inconsistent spatial measurement evidence')
    steps = [a for a in report['artifacts'] if a['format'] == 'step']
    if len(steps) != 1 or [steps[0]['sha256']] != step_hashes:
        raise ValueError('spatial measurement needs its original STEP')
    count = steps[0]['solid_count']
    context = dict(base_revision_id=str(revision_id), checkpoint_manifest_id=str(manifest_id),
                   artifact_sha256s=step_hashes)
    references = [c['scope']['object_ref'] for c in checks.values() if c['scope'].get('object_ref')]
    if references:
        if len(native_hashes) != 1:
            raise ValueError('selected spatial measurement needs the original native artifact')
        context.update(native_reference={'sha256': native_hashes[0]}, selected_objects=references)
    pools = _population_pools(contract)
    seen_inventories = {}
    for row in measurements.evidence:
        check = checks.get(row.check_id)
        if check is None or row.outcome == 'indeterminate':
            continue
        binding = row.details.get('measurement_binding')
        verify_measurement_binding(binding, check=check, acceptance_digest=contract.digest(),
                                   context=context, artifact_sha256s=step_hashes)
        if binding['status'] != 'bound':
            raise ValueError('unbound spatial measurement')
        if check['kind'] == 'void_connected':
            _verify_void_partition(check, row, count, bound=True)
        else:
            _verify_hole_inventory(check, row, count, bound=True)
        _verify_comparison(contract, check, row, pools, seen_inventories, bound=True)


def verify_geometry_evidence(report, *, request_sha256, acceptance, expected_solid_count, measurement_context=None):
    """Reject stale workers and stale cached evidence before authorizing a gate."""
    if tuple((measurement_context or {}).get('drawing_checks', ())) != getattr(report, 'drawing_checks', ()):
        raise ValueError('drawing checks differ from the reviewed request')
    svg = (measurement_context or {}).get("svg_sha256")
    checks = (measurement_context or {}).get("drawing_checks", ())
    if (svg or "cut_profile" in checks) and report.outcome == "passed":
        verify_drawing_evidence(
            (a.model_dump() for a in report.artifacts), svg_sha256=svg,
            checks=checks, dimensions=report.expected_dimensions_mm,
        )
    if report.request_sha256 != request_sha256:
        raise ValueError("geometry evidence belongs to a different measurement request")
    if measurement_context is not None:
        if sorted(a.sha256 for a in report.artifacts) != sorted(measurement_context['artifact_sha256s']):
            raise ValueError('geometry evidence belongs to a different manifest artifact')
    if acceptance is not None:
        if report.acceptance_contract is not None and report.acceptance_contract.digest() != acceptance.digest():
            raise ValueError("displayed measurement criteria differ from the acceptance contract")
        if report.acceptance is None or report.acceptance.contract_sha256 != acceptance.digest():
            raise ValueError("geometry evidence is not bound to the acceptance contract")
        measured_outcome = acceptance_outcome(acceptance, report.acceptance.evidence)
        if report.outcome == "passed" and measured_outcome != "passed":
            raise ValueError("required acceptance evidence did not pass")
        checks = {c.check_id: c for c in acceptance.checks}
        step_counts = [getattr(a, 'solid_count', None) for a in report.artifacts if a.format == 'step']
        step_count = step_counts[0] if len(step_counts) == 1 else None
        # Historical contracts remain readable, but neither a legacy contract
        # nor an old worker may authorize an incompletely enumerated inventory.
        for row in report.acceptance.evidence:
            check = checks[row.check_id].model_dump(mode='json')
            if check['kind'] == 'void_connected':
                _verify_void_partition(check, row, step_count, bound=measurement_context is not None)
            verify_component_selection(check, row.model_dump(mode='json'))
            verify_material_certificate(check, row.model_dump(mode='json'))
            from app.contracts.assembly_measurements import verify_assembly_certificate
            verify_assembly_certificate(check, row.model_dump(mode='json'))
            if check['kind'].startswith('hole_') and row.outcome != 'indeterminate':
                _verify_hole_inventory(check, row, step_count, bound=measurement_context is not None)
        if acceptance.schema_version == 'engineering-acceptance.v2':
            pools = _population_pools(acceptance)
            seen_inventories = {}
            for row in report.acceptance.evidence:
                if measurement_context is not None and (row.outcome != 'indeterminate' or row.details.get('measurement_binding')):
                    from app.contracts.measurement_binding import verify_measurement_binding
                    verify_measurement_binding(row.details.get('measurement_binding'),
                        check=checks[row.check_id].model_dump(mode='json'), acceptance_digest=acceptance.digest(),
                        context=measurement_context, artifact_sha256s=[a.sha256 for a in report.artifacts if a.format=='step'])
                    if row.outcome in {'passed', 'failed'} and row.details['measurement_binding']['status'] != 'bound':
                        raise ValueError('a definite measurement requires a bound scope')
                    if row.outcome != 'indeterminate':
                        selection = row.details['measurement_binding']['proof']['selection']
                        scope = checks[row.check_id].scope
                        if scope.gap_datum_mm is not None and selection.get('gap_datum_mm') != list(scope.gap_datum_mm):
                            raise ValueError('planar gap differs from its frozen datum')
                        if checks[row.check_id].kind == 'interference_volume':
                            overlap = selection.get('intersection_mm3')
                            pair = selection.get('component_pair', [])
                            if scope.component_pair and (
                                    pair != row.details.get('component_pair')
                                    or [item['region'] for item in pair] != [r.model_dump(mode='json') for r in scope.component_pair]
                                    or pair[0]['solid_index'] == pair[1]['solid_index']
                                    or any(item['method'] != 'unique_positive_volume_overlap' or item['clipped'] for item in pair)):
                                raise ValueError('interference requires two distinct frozen members')
                            method = 'occt_component_intersection' if scope.component_pair else 'occt_frozen_volume_intersection'
                            if (overlap is None or overlap < 0 or list(row.measured) != [overlap]
                                    or row.details.get('intersection_mm3') != overlap
                                    or row.method != method
                                    or row.details['numerical_tolerance'] != 0):
                                raise ValueError('interference differs from the frozen volume intersection')
                        if checks[row.check_id].kind == 'unchanged_material':
                            delta = row.details.get('material_difference')
                            if (not delta or not measurement_context.get('baseline_step')
                                    or (scope.restore_revision_id is not None and (
                                        row.method != 'occt_restored_material_symmetric_difference'
                                        or str(scope.restore_revision_id) != measurement_context['baseline_step']['revision_id']))
                                    or (scope.outer_chamfer_mm is None and scope.allowed_change is not None
                                        and row.method != 'occt_outside_edit_symmetric_difference')
                                    or delta.get('outer_chamfer_mm') != scope.outer_chamfer_mm
                                    or (scope.outer_chamfer_mm is not None and (
                                        row.method != 'occt_outer_chamfer_symmetric_difference'
                                        or not delta.get('baseline_edges')))
                                    or delta != selection.get('material_difference')
                                    or delta['baseline'] != measurement_context['baseline_step']
                                    or delta['base_mm3'] < 0
                                    or (delta['base_mm3'] == 0 and row.method != 'occt_outside_edit_symmetric_difference')
                                    or min(delta['removed_mm3'],delta['added_mm3']) < 0
                                    or list(row.measured) != [delta['added_mm3'] + delta['removed_mm3']]
                                    or row.details['numerical_tolerance'] != 0):
                                raise ValueError('material difference is not bound to the verified base')
                    if row.details.get('feature_count') is not None:
                        selection = row.details['measurement_binding']['proof']['selection']
                        if any(selection.get(key) != row.details.get(key) for key in ('feature_count','feature_failure')):
                            raise ValueError('feature cardinality differs from its bound scope evidence')
                check = checks[row.check_id].model_dump(mode='json')
                if check['kind'] == 'feature_pattern' and (row.outcome != 'indeterminate' or 'observations' in row.details):
                    _verify_pattern(check, row, bound=measurement_context is not None)
                if row.outcome == 'indeterminate':
                    continue
                _verify_comparison(acceptance, check, row, pools, seen_inventories,
                                   bound=measurement_context is not None)
        if report.outcome != measured_outcome and all(a.valid for a in report.artifacts):
            raise ValueError("geometry outcome differs from required acceptance evidence")
    if expected_solid_count is not None and report.outcome == "passed":
        solids = [a for a in report.artifacts if a.format in {"step", "stl"}]
        if not solids:
            raise ValueError("final solid count did not pass")
        steps = [a for a in solids if a.format == 'step']
        for artifact in solids:
            if (len(steps) == 1 and is_fused_assembly_preview(artifact.format, expected_solid_count,
                        steps[0].solid_count, acceptance.model_dump(mode='json') if acceptance else None,
                        measurement_context)):
                if artifact.regenerated_preview != (steps[0].sha256, artifact.sha256):
                    raise ValueError('assembly STL preview differs from final STEP')
                continue
            if artifact.solid_count == expected_solid_count:
                continue
            raise ValueError('final solid count did not pass')


def geometry_failure(report: DurableGeometryReport) -> dict[str, str | None]:
    """Map a failed gate into the existing bounded source-repair taxonomy."""
    return {
        "category": "validation",
        "error_code": "geometry_validation_failed",
        "error_message": "; ".join(report.issues)
        or "Geometry validation did not pass.",
        "runtime_error_type": "GeometryError",
    }


def indeterminate_geometry_report(
    *,
    outputs: tuple[dict, ...],
    expected_dimensions: dict[str, float],
    dimension_tolerance: float,
    issue: str,
) -> DurableGeometryReport:
    return DurableGeometryReport(
        schema_version="durable-geometry-report.v1",
        outcome="indeterminate",
        artifact_kind=(
            "profile"
            if outputs and all(item.get("format") == "dxf" for item in outputs)
            else "solid"
        ),
        expected_dimensions_mm=expected_dimensions,
        dimension_tolerance=dimension_tolerance,
        artifacts=tuple(
            GeometryArtifactEvidence(
                role=f"artifact-{index:02d}",
                filename=str(item["filename"]),
                format=str(item["format"]),
                sha256=str(item["sha256"]),
                size_bytes=int(item["size_bytes"]),
                parseable=False,
                valid=False,
                issues=(issue,),
            )
            for index, item in enumerate(outputs)
        ),
        issues=(issue,),
    )
