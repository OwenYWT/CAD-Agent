"""Versioned predicates; v1 contracts retain their exact serializer and semantics."""
import hashlib
import json
import math
from typing import Annotated, Literal, Union
from uuid import UUID

from pydantic import BeforeValidator, Field, TypeAdapter, model_validator, model_serializer

from app.contracts.acceptance import AcceptanceModel, AcceptanceContract, MeasurementScope
from app.contracts.acceptance_comparison import COMPARISON_POLICY_ID
from app.contracts.hole_populations import population_pools
from app.contracts.assembly_measurements import (
    ASSEMBLY_COUNTS,
    ASSEMBLY_DIMENSIONS,
    ASSEMBLY_PREDICATES,
    AssemblyMeasurement,
    assembly_kind,
)
from app.contracts.machined_feature_values import principal_axis

Quantity = Annotated[float, Field(strict=True, ge=0)]
Unit = Literal['mm', 'mm3', 'count']
_COUNT_KINDS = frozenset({'square_mouth', 'sealed_cavity', 'base_mount_hole_count', 'rectangular_opening_count', 'solid_count', 'hole_count', 'hole_through',
                          'void_connected', 'assembly_count', 'assembly_predicate', 'feature_pattern',
                          'cube_shape', 'sphere_shape', 'cylinder_shape'})


class SelectedMeasurementObject(AcceptanceModel):
    revision_id: str
    feature_id: str
    kernel_name: str = Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,79}$')
    type_id: Literal['PartDesign::Body', 'App::Link']
    parameter_state_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class ComponentRegion(AcceptanceModel):
    min_mm: tuple[float, float, float]
    max_mm: tuple[float, float, float]

    @model_validator(mode='after')
    def positive_volume(self):
        if any(a >= b for a, b in zip(self.min_mm, self.max_mm)):
            raise ValueError('component region must have positive volume')
        return self


class CylinderRegion(AcceptanceModel):
    start_mm: tuple[float, float, float]
    end_mm: tuple[float, float, float]
    radius_mm: float = Field(gt=0)

    @model_validator(mode='after')
    def distinct_caps(self):
        if self.start_mm == self.end_mm:
            raise ValueError('cylinder must have two distinct cap centers')
        return self


class MeasurementScopeV2(MeasurementScope):
    restore_revision_id: UUID | None = Field(default=None, description=(
        'For unchanged_material when undoing the entire last material change, compare ALL candidate '
        'material to the verified direct parent STEP. Supply only the available parent revision ID. '
        'This is a measurement reference and grants no write or rollback permission.'))
    outer_chamfer_mm: float | None = Field(default=None, gt=0, description=(
        'Positive verification of every exterior edge. The kernel constructs an independent solid by '
        'chamfering ALL exterior edges of the sealed convex planar base at this equal setback, preserving '
        'bore mouths. If allowed_change is also present, subtract that exact cylinder from the reference only. '
        'Compare the FULL resulting solid to the candidate by symmetric difference. Missing, partial, '
        'oversized or undersized chamfers and any additional cuts at the bore mouths all fail.'))
    allowed_change: ComponentRegion | CylinderRegion | None = Field(default=None, description=(
        'For unchanged_material WITHOUT outer_chamfer_mm, compare the ENTIRE base and candidate outside this world box or '
        'finite cylinder. Freeze the smallest permitted change volume before execution. '
        'Use a separate measurement for the intended result inside it.'))
    gap_datum_mm: tuple[float, float, float] | None = Field(default=None, description=(
        'World point strictly INSIDE the intended open gap, with axis normal to the faces. '
        'Fix this datum before construction or reuse the verified datum of the base revision.'))
    assembly_measurement: AssemblyMeasurement | None = None
    wall_mode: Literal['continuous_normal', 'surface_normal', 'radial', 'local_probe',
                       'side_walls', 'cavity_floor'] = 'continuous_normal'
    frame: Literal['world', 'bounds_center', 'bounds_min', 'selected_object'] = 'world'
    object_ref: SelectedMeasurementObject | None = None
    component_pair: tuple[ComponentRegion, ComponentRegion] | None = Field(default=None, description=(
        'For interference_volume between two delivered solids. Two world selection boxes, each '
        'overlapping material of only one distinct member. Intersect the complete members, not the boxes.'))
    component_region: ComponentRegion | None = Field(default=None,
        description='Explicit source-authorized world region selecting exactly one whole solid by positive-volume overlap. Never clips geometry or selects by nominal.')

    @model_serializer(mode='wrap')
    def retain_existing_digest(self, handler):
        result = handler(self)
        if self.restore_revision_id is None:
            result.pop('restore_revision_id', None)
        if self.allowed_change is None:
            result.pop('allowed_change', None)
        if self.outer_chamfer_mm is None:
            result.pop('outer_chamfer_mm', None)
        if self.gap_datum_mm is None:
            result.pop('gap_datum_mm', None)
        if self.component_pair is None:
            result.pop('component_pair', None)
        if self.component_region is None:
            result.pop('component_region', None)
        if self.assembly_measurement is None:
            result.pop('assembly_measurement', None)
        return result

    @model_validator(mode='after')
    def coordinate_authority(self):
        if self.assembly_measurement is not None:
            assembly_kind(self.assembly_measurement)
            if (self.frame != 'world' or self.object_ref or self.component_region or self.axis is not None
                    or self.point_mm is not None or self.centers_mm or self.region_min_mm is not None):
                raise ValueError('assembly roles require the complete independently inventoried assembly')
        if self.frame=='selected_object' and self.object_ref is None:
            raise ValueError('local measurement coordinates require a frozen user-selected object')
        if self.object_ref is not None and self.frame!='selected_object':
            raise ValueError('selected object measurements must retain their authorized local frame')
        if self.component_region is not None and (self.frame != 'world' or self.object_ref is not None):
            raise ValueError('component regions require explicit world coordinates and cannot replace native selection authority')
        return self


class RequirementBindingError(ValueError):
    def __init__(self, code: str, message: str, *, details: dict | None = None):
        self.code = code
        self.message = message
        self.details = details
        super().__init__(code + ': ' + message)


class SourceRequirementUnavailable(RequirementBindingError):
    """A source capability/authority failure cannot be repaired by another LLM call."""


class EqualComparison(AcceptanceModel):
    op: Literal['eq']
    value: Quantity
    unit: Unit
    tolerance_minus: Quantity = 0.
    tolerance_plus: Quantity = 0.
    tolerance_source_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def tolerance_authority(self):
        if (self.tolerance_minus or self.tolerance_plus) and not self.tolerance_source_refs:
            raise ValueError('requirement_tolerance_unbound: positive engineering tolerance requires a verified source')
        return self


class LowerComparison(AcceptanceModel):
    op: Literal['ge']
    lower: Quantity
    unit: Unit


class UpperComparison(AcceptanceModel):
    op: Literal['le']
    upper: Quantity
    unit: Unit


class RangeComparison(AcceptanceModel):
    op: Literal['range']
    lower: Quantity
    upper: Quantity
    unit: Unit

    @model_validator(mode='after')
    def ordered(self):
        if self.lower > self.upper:
            raise ValueError('comparison lower bound exceeds upper bound')
        return self


Comparison = Annotated[Union[EqualComparison, LowerComparison, UpperComparison, RangeComparison],
                       Field(discriminator='op')]


class SourceReference(AcceptanceModel):
    reference_id: str = Field(min_length=1)
    source_input_id: str = Field(min_length=1)
    source_kind: Literal['user', 'confirmed']
    source_span: tuple[int, int]
    source_quote: str = Field(min_length=1)


class DesignRequestReference(SourceReference):
    # A request for one CAD design can contain an assembly of multiple solids.
    # Delivery is the existing single branch/revision/document transaction;
    # this is deliberately not a geometric solid-count assertion.
    count: Literal[1]
    delivery_unit: Literal['cad_document'] = 'cad_document'


class ExternalDimensionReference(SourceReference):
    property: Literal['plate_thickness']
    comparison: Comparison

    @model_validator(mode='after')
    def length_input(self):
        if self.comparison.unit != 'mm':
            raise ValueError('external plate thickness requires a length')
        return self


class SourceContextV1(AcceptanceModel):
    schema_version: Literal['source-context.v1'] = 'source-context.v1'
    execution_scope: Literal['cad_geometry', 'concept_geometry'] = 'cad_geometry'
    design_requests: tuple[DesignRequestReference, ...] = ()
    external_references: tuple[ExternalDimensionReference, ...] = ()
    unverified_aspects: tuple[Literal['physical_fit', 'clamping_force'], ...] = ()

    @model_validator(mode='after')
    def bounded_context(self):
        refs = [r.reference_id for r in (*self.design_requests, *self.external_references)]
        if len(refs) != len(set(refs)):
            raise ValueError('source context references must be unique')
        if self.external_references and (self.execution_scope != 'concept_geometry'
                or self.unverified_aspects != ('physical_fit', 'clamping_force')):
            raise ValueError('external clearance does not certify physical fit or clamping force')
        return self


class VerificationNoticeV1(AcceptanceModel):
    schema_version: Literal['verification-notice.v1'] = 'verification-notice.v1'
    category: Literal['manufacturing_process', 'water_protection', 'physical_performance']
    source_refs: tuple[SourceReference, ...] = Field(min_length=1)
    message: str = Field(min_length=1, max_length=1000)
    status: Literal['unverified'] = 'unverified'


class HoleGroupRef(AcceptanceModel):
    schema_version: Literal['hole-group.v1'] = 'hole-group.v1'
    group_id: str = Field(min_length=1, max_length=512,
        description='Server-owned counted hole phrase identity. Groups jointly partition ALL measured holes in the same scope; this is not a geometry selector.')


class PocketFrame(AcceptanceModel):
    """Directions in document coordinates. Local Y is normal cross X."""
    normal: tuple[float, float, float]
    x_axis: tuple[float, float, float]

    @model_validator(mode='after')
    def orthonormal(self):
        if (abs(math.hypot(*self.normal) - 1) > 1e-7 or abs(math.hypot(*self.x_axis) - 1) > 1e-7
                or abs(math.fsum(a*b for a, b in zip(self.normal, self.x_axis))) > 1e-7):
            raise ValueError('Pocket frame requires perpendicular unit vectors')
        return self


class FeaturePattern(AcceptanceModel):
    """A server-bound group of analytic features on the final solid, in mm."""
    feature: Literal['bore', 'projection', 'blend', 'pocket', 'outer_cylinder'] = Field(description=(
        'bore checks cylindrical openings. projection requires count and measures horizontal top faces. '
        'blend counts curved faces by radius and surface (torus or partial cylinder), never flat bevels. '
        'pocket verifies an open, flat rectangular recess with straight walls, size [x, y], optional depth '
        'and centering. Defaults to world +Z and no islands. Supply pocket_frame for local axes and '
        'island_count for rectangular islands only. '
        'outer_cylinder measures a complete outward coaxial cylindrical wall. A projection diameter requires a circular rim and matching wall.'
    ))
    count: int | None = Field(default=None, ge=0)
    diameter: Quantity | None = None
    depth: Quantity | None = None
    through: bool | None = None
    width: Quantity | None = None
    pitch_diameter: Quantity | None = None
    equally_spaced: bool = False
    centers: tuple[tuple[float, float], ...] = ()
    center_frame: Literal['world', 'bounds_center'] = 'world'
    size: tuple[Quantity, Quantity] | None = None
    pocket_frame: PocketFrame | None = None
    island_count: int | None = Field(default=None, ge=0, strict=True)
    radius: Quantity | None = None
    surface: Literal['torus', 'cylinder'] | None = None
    centered: bool | None = None
    entrance: Literal['+z', '-z'] | None = Field(default=None, description=(
        'Blind bore only. A clear through passage opens at both ends and has no single entrance.'))
    total_bores: int | None = Field(default=None, ge=1)
    edge_offset: Quantity | None = None
    layout: Literal['corners', 'x', 'y', 'radial'] | None = None
    limits: tuple[float, float] | None = None
    spacing: Quantity | None = None
    spacing_axis: Literal['x', 'y'] | None = None
    full_span: bool | None = None
    on_projection: bool | None = None
    base_thickness: Quantity | None = None
    sweep_degrees: float | None = None
    start_degrees: float | None = None

    @model_validator(mode='after')
    def counted_group(self):
        if self.center_frame != 'world' and (self.feature != 'bore' or not self.centers):
            raise ValueError('bounds_center coordinates require explicit bore centers')
        if self.edge_offset is not None and (self.feature != 'bore' or self.layout != 'corners'):
            raise ValueError('edge offset requires a corner bore group')
        if self.count == 0 and (self.feature != 'bore' or self.through is None):
            raise ValueError('a zero count requires an excluded bore type')
        return self

    def validate_probe_fields(self) -> None:
        """Reject unsupported filters on new proposals before freezing a target.

        Mirrors feature_patterns.pattern_matches. Historical evidence retains
        its original serializer and can still be loaded without re-planning.
        """
        supported = {
            'blend': {'count', 'radius', 'surface'},
            'outer_cylinder': {'diameter'},
            'pocket': {'size', 'depth', 'centered', 'pocket_frame', 'island_count'},
            'projection': {'count', 'depth', 'base_thickness', 'centers', 'diameter',
                           'width', 'layout', 'equally_spaced', 'spacing'},
            'bore': {'count', 'diameter', 'depth', 'through', 'total_bores', 'centered',
                     'centers', 'center_frame', 'pitch_diameter', 'equally_spaced',
                     'entrance', 'on_projection', 'layout', 'edge_offset'},
        }[self.feature]
        if self.feature == 'bore':
            if self.through is True and self.entrance is not None:
                raise ValueError('A through bore has two open ends. Omit entrance for through=true.')
            if self.layout not in (None, 'corners'):
                raise ValueError('Use explicit bore centers or a pitch diameter for this bore layout')
            if self.equally_spaced and not self.pitch_diameter:
                raise ValueError('Equal angular spacing requires a positive pitch diameter')
            if self.count == 0:
                supported -= {'depth', 'entrance', 'on_projection', 'edge_offset', 'equally_spaced'}
        if self.feature == 'projection':
            if self.count is None:
                raise ValueError('Projection inventories require count')
            if self.layout == 'radial':
                supported |= {'sweep_degrees', 'start_degrees'}
                supported.discard('spacing')
            elif self.layout in ('x', 'y'):
                supported |= {'limits', 'full_span'}
            elif self.layout == 'corners':
                supported.discard('equally_spaced')
                if self.spacing is not None:
                    supported.add('spacing_axis')
                    if not self.spacing_axis:
                        raise ValueError('Corner spacing requires a spacing axis')
        if self.feature == 'pocket':
            if self.size is None:
                raise ValueError('Pocket measurement requires both footprint dimensions in size')
            if min(self.size) <= 0 or self.depth == 0:
                raise ValueError('Pocket dimensions and depth must be positive')
        if self.centered is False or self.full_span is False or self.on_projection is False:
            raise ValueError('Only positive selectors are supported for centering, full span and projection location')
        fields = set(self.model_dump(exclude_defaults=True)) - {'feature'}
        if extra := fields - supported:
            raise ValueError(f'Unsupported {self.feature} fields {sorted(extra)}. Measurable fields: {sorted(supported)}')

    @model_serializer(mode='wrap')
    def geometry_fields(self, handler):
        result = handler(self)
        if self.center_frame == 'world':
            result.pop('center_frame', None)
        for name in ('pocket_frame', 'island_count', 'surface', 'centered', 'entrance', 'total_bores', 'edge_offset', 'layout', 'limits', 'spacing',
                     'spacing_axis', 'full_span', 'on_projection', 'base_thickness', 'sweep_degrees', 'start_degrees'):
            if result.get(name) is None:
                result.pop(name, None)
        return result


MeasurementKind = Literal['solid_count', 'overall_dimension', 'feature_pattern', 'hole_count', 'hole_diameter',
                  'hole_depth', 'hole_through', 'hole_position', 'wall_thickness', 'volume', 'void_connected',
                  'surface_clearance', 'planar_gap', 'bounding_box', 'unchanged_material', 'interference_volume',
                  'assembly_dimension', 'assembly_count', 'assembly_predicate',
                  'cylinder_diameter', 'cylinder_radius', 'cylinder_height', 'sphere_diameter', 'sphere_radius',
                  'annular_segment_diameter', 'annular_segment_height', 'solid_segment_diameter', 'solid_segment_height',
                  'square_mouth', 'square_mouth_width', 'sealed_cavity', 'mounting_plate_gauge', 'base_mount_hole_count',
                  'motor_axis_height', 'base_pitch_short', 'base_pitch_long',
                  'fillet_radius', 'rectangular_opening_count', 'rectangular_opening_bounds',
                  'semicircular_cut_diameter', 'semicircular_cut_position',
                  'notched_tube_outer_diameter', 'notched_tube_bore_diameter', 'notched_tube_wall_thickness',
                  'cube_edge', 'cube_shape', 'sphere_shape', 'cylinder_shape']


PLANAR_GAP_SCOPE = (
    "planar_gap requires exactly one pair of opposing planar faces with projected overlap "
    "and no intervening material in the finished STEP. Both rays from a datum along the normal "
    "must hit those faces. This excludes through passages and solid thickness. "
    "An axis filters parallel normals only. "
    "Multiple open spaces, separate pads or split faces can make the scope ambiguous. "
    "When given gap_datum_mm the open normal prism of the pair must contain that world point "
    "strictly inside it. Keep it clear throughout edits. Target values never select a pair. "
    "Use a region only when justified by the inputs. "
    "For an external rectangular mating part, separately measure interference_volume eq 0 mm3 "
    "in its complete frozen world envelope (region_min_mm, region_max_mm). Surface contact is allowed. "
    "For two delivered members, use interference_volume with component_pair instead. "
    "A local gap alone cannot establish fit or force."
)


# Planning clients use this with the published schema. Keep the schema of
# recorded requests unchanged, including its original field descriptions.
MEASUREMENT_SCOPE_REFERENCE = (
    'A probe consumes only the fields documented for that operation. '
    'For holes in a manufactured member, use component_region to locate one complete solid. '
    'For an installed passage, use a world region around the shaft midpoint without component_region. '
    'This requires unambiguous member ownership and checks shaft and end blockage against all members. '
    'It does not certify fastener insertion clearance. '
    'void_connected compares air probes inside the declared region. Include all possible connecting '
    'paths in the region and omit component_region to measure the assembled state. '
    'Geometric closure alone does not establish physical leak resistance. '
    'bounding_box uses scope.component_region both to select one complete solid by positive volume '
    'and as the six expected world bounds. It compares the absolute residuals to zero mm. '
    'A small locator inside material will compare the solid against that small box. '
    'region_min_mm and region_max_mm do not supply an alternative target for this operation. '
    'assembly_dimension, assembly_count and assembly_predicate all require successful reconstruction '
    'of the entire rectangular assembly. The kernel expects two solids, one unique unobstructed '
    'four-sided rectangular cavity with a plain floor, a rectangular lid and fully accounted material. '
    'External tabs must be rectangular. Additional material or unclassified cuts invalidate the '
    'whole reconstruction, including local readings. Other independent probes remain available.'
)


class AcceptanceCheckV2(AcceptanceModel):
    check_id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]*$')
    kind: MeasurementKind = Field(description=(
        f'{PLANAR_GAP_SCOPE} '
        'square_mouth_width measures the four straight inner edges of a unique square rim at the top (+Z). '
        'sealed_cavity proves that closing only this rim isolates a positive-volume cavity. '
        'mounting_plate_gauge measures straight through-bore lengths on both orthogonal bracket plates. '
        'base_mount_hole_count counts cylindrical passages opening at the bottom mounting plane. '
        'bounding_box compares zero residual against all six world-coordinate bounds of one whole solid. '
        'For an axis-aligned rectangular prism centered at a specified world position, derive min/max '
        'as center minus/plus half the given dimensions and use scope.component_region. '
        'All cylinder_*, sphere_* and cube_* kinds certify a complete '
        'material primitive, including its entire boundary; they do not apply to a pierced, cut or joined primitive. '
        'overall_dimension measures the complete selected solid(s) along scope.axis; it is not a component '
        'dimension unless scope selects that component. hole_through independently checks the complete shaft passage. '
        'annular_segment_diameter/height measure a complete coaxial annular band selected by a world axis and '
        'an interior point on that axis. solid_segment_diameter/height use the same selector on a solid circular step. '
        'fillet_radius verifies all twelve edges of a world-axis rectangular block, or all four edges parallel '
        'to scope.axis for an extruded rounded rectangle. rectangular_opening_count inventories every straight '
        'rectangular through-opening in a world-axis rectangular plate along scope.axis; rectangular_opening_bounds '
        'compares all six world bounds with region_min_mm/max_mm (eq 0 mm), selecting the opening by its interior midpoint. '
        'semicircular_cut_diameter and semicircular_cut_position certify a single through semicircular edge notch '
        'on a rectangular plate or a transverse half-cylinder cut on a tube. Supply the cutter axis; position compares '
        'zero transverse residual to point_mm on the intended cut axis. notched_tube_outer_diameter, '
        'notched_tube_bore_diameter and notched_tube_wall_thickness measure the tubular stock along scope.axis '
        'with that complete cut accounted for and its bore open end to end. '
        'For segment measurements the axial endpoints come from the actual outer cylindrical face, never '
        'from target dimensions. Use separate checks at each distinct step; bore passage remains a separate check.'))
    description: str = Field(min_length=1)
    source_quote: str = Field(min_length=1)
    source_kind: Literal['user', 'confirmed', 'assumption'] = 'user'
    required: bool = True
    binding_ref: str = Field(min_length=1, description='Supplied quotation reference ID, or saved source_input_id when no quotation reference covers the condition; never invent a source.')
    comparison: Comparison
    scope: MeasurementScopeV2 = Field(default_factory=MeasurementScopeV2)
    hole_group: HoleGroupRef | None = None
    pattern: FeaturePattern | None = None

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler.resolve_ref_schema(super().__get_pydantic_json_schema__(core_schema, handler))
        return cls.measurement_schema(schema)

    @staticmethod
    def measurement_schema(schema):
        """Publish the kernel's measurement restrictions to every proposing tool."""
        def when(kind, **properties):
            return {'if': {'properties': {'kind': {'const': kind}}},
                    'then': {'properties': properties, 'required': list(properties)}}

        schema['allOf'] = [
            when(kind, scope={'required': ['assembly_measurement'], 'properties': {
                'assembly_measurement': {'enum': sorted(names)}, 'frame': {'const': 'world'},
                'axis': {'type': 'null'}, 'point_mm': {'type': 'null'}, 'centers_mm': {'maxItems': 0},
                'region_min_mm': {'type': 'null'}, 'region_max_mm': {'type': 'null'},
                'object_ref': {'type': 'null'}, 'component_region': {'type': 'null'}}},
                comparison={'properties': {'unit': {'const': 'mm' if kind == 'assembly_dimension' else 'count'}}})
            for kind, names in [('assembly_dimension', ASSEMBLY_DIMENSIONS), ('assembly_count', ASSEMBLY_COUNTS),
                                ('assembly_predicate', ASSEMBLY_PREDICATES)]
        ] + [
            {'if': {'required': ['hole_group'], 'properties': {'hole_group': {'type': 'object'}}},
             'then': {'properties': {'kind': {'enum': ['hole_count', 'hole_diameter', 'hole_depth', 'hole_through']}}}},
            when('hole_through', comparison={'properties': {
                'op': {'const': 'eq'}, 'value': {'const': 1}, 'unit': {'const': 'count'}}}),
            # The default empty scope is also valid for planar_gap.
            {'if': {'properties': {'kind': {'const': 'planar_gap'}}}, 'then': {'properties': {
                'scope': {'properties': {'centers_mm': {'maxItems': 0}, 'point_mm': {'type':'null'}}}}}},
            {'if': {'required': ['scope'], 'properties': {'scope': {'required': ['gap_datum_mm'],
                    'properties': {'gap_datum_mm': {'type': 'array'}}}}},
             'then': {'properties': {'kind': {'const': 'planar_gap'}, 'scope': {
                 'required': ['axis'], 'properties': {'axis': {'type': 'array'}, 'frame': {'const': 'world'},
                   'region_min_mm': {'type': 'null'}, 'region_max_mm': {'type': 'null'},
                   'component_region': {'type': 'null'}}}}}},
            when('bounding_box',
                 scope={'required': ['component_region'], 'properties': {
                     'frame': {'const': 'world'}, 'component_region': {'type': 'object'}}},
                 comparison={'properties': {'op': {'const': 'eq'}, 'value': {'const': 0}, 'unit': {'const': 'mm'}}}),
            {'if': {'properties': {'scope': {'required': ['allowed_change'],
                 'properties': {'allowed_change': {'type': 'object'}}}}, 'required': ['scope']},
             'then': {'properties': {'kind': {'const': 'unchanged_material'}}}},
            {'if': {'properties': {'scope': {'required': ['outer_chamfer_mm'],
                 'properties': {'outer_chamfer_mm': {'type': 'number'}}}}, 'required': ['scope']},
             'then': {'properties': {'kind': {'const': 'unchanged_material'},
                       'scope': {'properties': {'allowed_change': {'anyOf': [
                           {'type': 'null'}, {'type': 'object', 'required': ['radius_mm']}]}}}}}},
            {'if': {'properties': {'scope': {'required': ['restore_revision_id'],
                 'properties': {'restore_revision_id': {'type': 'string'}}}}, 'required': ['scope']},
             'then': {'properties': {'kind': {'const': 'unchanged_material'},
                 'scope': {'properties': {k: {'type':'null'} for k in (
                     'allowed_change', 'outer_chamfer_mm', 'region_min_mm', 'region_max_mm')}}}}},
            when('unchanged_material',
                 scope={'oneOf': [
                     {'required': ['restore_revision_id'], 'properties': {'restore_revision_id': {'type': 'string'}}},
                     {'required': ['region_min_mm', 'region_max_mm'], 'properties': {
                         'outer_chamfer_mm': {'type':'null'}, 'allowed_change': {'type': 'null'},
                         'region_min_mm': {'type': 'array'}, 'region_max_mm': {'type': 'array'}}},
                     {'anyOf': [{'required': [key], 'properties': {key: {'type': value}}}
                                for key, value in [('allowed_change', 'object'), ('outer_chamfer_mm', 'number')]],
                      'properties': {'region_min_mm': {'type': 'null'}, 'region_max_mm': {'type': 'null'}}}],
                     'properties': {'frame': {'const': 'world'}, 'axis': {'type': 'null'},
                         'point_mm': {'type': 'null'}, 'centers_mm': {'maxItems': 0}, 'component_region': {'type': 'null'}}},
                 comparison={'properties': {'op': {'const': 'eq'}, 'value': {'const': 0}, 'unit': {'const': 'mm3'},
                     'tolerance_minus': {'const': 0}, 'tolerance_plus': {'const': 0}}}),
            when('interference_volume',
                 scope={'oneOf': [
                     {'required': ['component_pair'], 'properties': {'component_pair': {'type':'array'},
                         'region_min_mm': {'type':'null'}, 'region_max_mm': {'type':'null'}}},
                     {'required': ['region_min_mm', 'region_max_mm'], 'properties': {
                         'component_pair': {'type':'null'}, 'region_min_mm': {'type':'array'}, 'region_max_mm': {'type':'array'}}}],
                     'properties': {'frame': {'const': 'world'},
                     'axis': {'type': 'null'}, 'point_mm': {'type': 'null'}, 'centers_mm': {'maxItems': 0},
                     'component_region': {'type': 'null'}}},
                 comparison={'properties': {'op': {'const': 'eq'}, 'value': {'const': 0}, 'unit': {'const': 'mm3'},
                     'tolerance_minus': {'const': 0}, 'tolerance_plus': {'const': 0}}}),
            when('void_connected', scope={'required': ['centers_mm', 'region_min_mm', 'region_max_mm'],
                 'description': 'Use at least two distinct void points strictly inside the region on all axes, excluding its boundary.',
                 'properties': {'centers_mm': {'minItems': 2, 'uniqueItems': True},
                                'region_min_mm': {'type':'array'}, 'region_max_mm': {'type':'array'}}}),
        ]
        for kind in ('assembly_predicate', 'square_mouth', 'sealed_cavity', 'feature_pattern',
                     'cube_shape', 'sphere_shape', 'cylinder_shape'):
            schema['allOf'].append(when(kind, comparison={
                'required': ['op', 'value', 'unit'], 'properties': {
                    'op': {'const': 'eq'}, 'value': {'const': 1}, 'unit': {'const': 'count'}}}))
        for kind, fields in (
            ('rectangular_opening_count', ['axis']),
            ('rectangular_opening_bounds', ['axis', 'region_min_mm', 'region_max_mm']),
            ('semicircular_cut_position', ['axis', 'point_mm']),
            ('semicircular_cut_diameter', ['axis']),
            ('notched_tube_outer_diameter', ['axis']), ('notched_tube_bore_diameter', ['axis']),
            ('notched_tube_wall_thickness', ['axis']), ('solid_segment_diameter', ['axis', 'point_mm']),
            ('solid_segment_height', ['axis', 'point_mm']),
        ):
            schema['allOf'].append(when(kind, scope={'required': fields, 'properties': {
                'frame': {'const': 'world'}, **{field: {'type': 'array'} for field in fields}}}))
        # The tool sees the same measurement dimensions and discrete quantities
        # the server enforces when it freezes the returned plan.
        schema['allOf'].append({
            'if': {'properties': {'kind': {'enum': sorted(_COUNT_KINDS)}}},
            'then': {'properties': {'comparison': {'properties': {
                'unit': {'const': 'count'}, **{key: {'type': 'integer'} for key in ('value', 'lower', 'upper')},
                'tolerance_minus': {'const': 0}, 'tolerance_plus': {'const': 0}}}}},
            'else': {'if': {'properties': {'kind': {'enum': ['volume', 'unchanged_material', 'interference_volume']}}},
                     'then': {'properties': {'comparison': {'properties': {'unit': {'const': 'mm3'}}}}},
                     'else': {'properties': {'comparison': {'properties': {'unit': {'const': 'mm'}}}}}},
        })
        return schema

    @model_serializer(mode='wrap')
    def retain_existing_digest(self, handler):
        result = handler(self)
        if self.hole_group is None:
            result.pop('hole_group', None)
        if self.pattern is None:
            result.pop('pattern', None)
        return result

    @model_validator(mode='after')
    def measurement_definition(self):
        if self.required != (self.source_kind != 'assumption'):
            raise ValueError('requiredness must match verified provenance')
        kind, scope, comparison = self.kind, self.scope, self.comparison
        if (kind == 'feature_pattern') != (self.pattern is not None):
            raise ValueError('feature_pattern requires a frozen feature definition')
        if self.pattern is not None and (scope != MeasurementScopeV2() or
                not isinstance(comparison, EqualComparison) or comparison.value != 1):
            raise ValueError('feature patterns compare complete groups on the final solid')
        if self.hole_group is not None and kind not in {
            'hole_count', 'hole_diameter', 'hole_depth', 'hole_through'
        }:
            raise ValueError('hole_group applies only to hole population checks')
        if kind.startswith(('annular_segment_', 'solid_segment_')) and (scope.frame != 'world' or scope.axis is None
                or scope.point_mm is None or scope.centers_mm or scope.region_min_mm is not None):
            raise ValueError('annular segment requires a world axis and an interior axis point, without clipping regions')
        count = kind in _COUNT_KINDS
        if kind in {'fillet_radius', 'rectangular_opening_count', 'rectangular_opening_bounds',
                    'semicircular_cut_diameter', 'semicircular_cut_position'} or kind.startswith('notched_tube_'):
            if (scope.frame != 'world' or scope.centers_mm or scope.object_ref
                    or kind != 'fillet_radius' and scope.axis is None
                    or (kind == 'rectangular_opening_bounds') != (scope.region_min_mm is not None)
                    or (kind == 'semicircular_cut_position') != (scope.point_mm is not None)):
                raise ValueError(f'{kind} requires its world feature scope')
            if (kind in {'rectangular_opening_bounds','semicircular_cut_position'} and
                    (not isinstance(comparison, EqualComparison) or comparison.value != 0)):
                raise ValueError(f'{kind} compares zero position residual')
            if kind=='rectangular_opening_bounds' and any(a >= b for a,b in zip(scope.region_min_mm,scope.region_max_mm)):
                raise ValueError('opening bounds must enclose positive volume')
            if scope.axis is not None and (kind == 'fillet_radius' or kind.startswith('rectangular_opening_')):
                principal_axis(scope.axis)
        if kind.startswith('assembly_') or scope.assembly_measurement is not None:
            if assembly_kind(scope.assembly_measurement) != kind:
                raise ValueError('assembly role does not define this measurement kind')
            if kind == 'assembly_predicate' and (not isinstance(comparison, EqualComparison) or comparison.value != 1):
                raise ValueError('assembly relationship requires an exact positive predicate')
        if comparison.unit != ('count' if count else 'mm3' if kind in {'volume','unchanged_material','interference_volume'} else 'mm'):
            raise ValueError('comparison unit does not match measurement quantity')
        if count:
            if any(v != int(v) for k, v in comparison.model_dump().items() if k in {'value', 'lower', 'upper'}):
                raise ValueError('counts must be integers')
            if isinstance(comparison, EqualComparison) and (comparison.tolerance_minus or comparison.tolerance_plus):
                raise ValueError('counts do not accept engineering tolerance')
        if kind in {'square_mouth', 'square_mouth_width', 'sealed_cavity', 'mounting_plate_gauge', 'base_mount_hole_count',
                    'base_pitch_short', 'base_pitch_long', 'motor_axis_height'} and scope != MeasurementScopeV2(component_region=scope.component_region):
            raise ValueError('this measurement requires the entire upright manufactured solid')
        if kind in {'square_mouth', 'sealed_cavity'} and (not isinstance(comparison, EqualComparison) or comparison.value != 1):
            raise ValueError('cavity shape requires an exact positive predicate')
        if kind == 'hole_through' and (not isinstance(comparison, EqualComparison) or comparison.value != 1):
            raise ValueError('hole_through requires an exact unobstructed passage predicate (1)')
        if kind in {'cube_shape', 'sphere_shape', 'cylinder_shape'} and (
                not isinstance(comparison, EqualComparison) or comparison.value != 1):
            raise ValueError('material shape requires its complete primitive boundary (1)')
        if kind.startswith('cube_') and scope.axis is not None:
            raise ValueError('cube edges are intrinsic; explicit world-axis extents need separate measurements')
        if kind == 'hole_position':
            if not scope.centers_mm or scope.axis is None:
                raise ValueError('hole positions require centers and an axis')
            if not isinstance(comparison, EqualComparison) or comparison.value != 0:
                raise ValueError('hole_position compares zero transverse position residual')
        if kind == 'overall_dimension' and scope.axis is None:
            raise ValueError('overall dimension requires an explicit axis')
        if kind == 'bounding_box' and (scope.component_region is None
                or not isinstance(comparison, EqualComparison) or comparison.value != 0):
            raise ValueError('bounding_box requires scope.component_region with min_mm and max_mm for the '
                             'whole solid and comparison eq 0 mm. Use overall_dimension for an axis length.')
        if kind == 'surface_clearance' and len(scope.centers_mm) != 2:
            raise ValueError('surface clearance requires two explicit face points')
        if kind == 'planar_gap' and (scope.centers_mm or scope.point_mm is not None):
            raise ValueError('planar_gap requires a unique face pair, not guessed surface points')
        if scope.gap_datum_mm is not None and (
                kind != 'planar_gap' or scope.axis is None or scope.frame != 'world'
                or scope.component_region or scope.region_min_mm is not None):
            raise ValueError('gap_datum_mm selects an open planar gap along a world axis without clipping')
        whole = scope.allowed_change is not None or scope.outer_chamfer_mm is not None
        if scope.component_pair is not None:
            if kind != 'interference_volume' or scope != MeasurementScopeV2(component_pair=scope.component_pair):
                raise ValueError('component_pair selects two complete world solids for interference_volume only')
            if scope.component_pair[0] == scope.component_pair[1]:
                raise ValueError('component_pair requires distinct selectors')
            whole = True
        elif scope.restore_revision_id is not None:
            if kind != 'unchanged_material' or scope != MeasurementScopeV2(restore_revision_id=scope.restore_revision_id):
                raise ValueError('A restored material comparison must cover the entire direct parent')
            whole = True
        elif whole and (kind != 'unchanged_material' or scope != MeasurementScopeV2(
                allowed_change=scope.allowed_change, outer_chamfer_mm=scope.outer_chamfer_mm)):
            raise ValueError('whole-model edit verification cannot be clipped to a local region')
        if scope.outer_chamfer_mm is not None and isinstance(scope.allowed_change, ComponentRegion):
            raise ValueError('cannot mask outer chamfers with a box')
        if kind in {'unchanged_material', 'interference_volume'}:
            if not whole and (
                    scope.region_min_mm is None or scope != MeasurementScopeV2(
                        region_min_mm=scope.region_min_mm, region_max_mm=scope.region_max_mm)
                    or any(a >= b for a,b in zip(scope.region_min_mm, scope.region_max_mm))):
                raise ValueError(f'{kind} requires a positive world volume')
            if (not isinstance(comparison, EqualComparison) or comparison.value != 0
                    or comparison.tolerance_plus or comparison.tolerance_minus):
                raise ValueError(f'{kind} requires eq 0 mm3 without slack')
        if kind == 'wall_thickness' and scope.wall_mode in {'continuous_normal', 'side_walls', 'cavity_floor'} and (
                scope.point_mm is not None or scope.centers_mm or scope.region_min_mm is not None):
            raise ValueError('whole-part wall coverage cannot use local selectors')
        if kind.startswith(('cylinder_', 'sphere_', 'cube_')) and (
                scope.point_mm is not None or scope.centers_mm or scope.region_min_mm is not None):
            raise ValueError('material primitive dimensions require a complete selected solid, not local probes or clips')
        if kind == 'void_connected' and (not isinstance(comparison, EqualComparison)
                or comparison.value not in {0, 1} or len(scope.centers_mm) < 2 or scope.region_min_mm is None):
            raise ValueError('void connectivity requires exact 0/1, interior probes and region')
        return self


class AcceptanceContractV2(AcceptanceModel):
    schema_version: Literal['engineering-acceptance.v2'] = 'engineering-acceptance.v2'
    objective: str = Field(min_length=1)
    checks: tuple[AcceptanceCheckV2, ...]
    unresolved: tuple[str, ...] = ()
    verification_limits: tuple[str, ...] = Field(default=(), description=(
        'Required conditions that the available geometric measurement tools cannot verify. '
        'Not source-parser diagnostics, export requirements, optional advice or physical-performance disclaimers. '
        'The server separately records unverified manufacturing/material/waterproof performance from saved user intent.'))
    manual_review_only: bool = Field(default=False, description=(
        'All verification limits are verbatim user criteria for manual review. '
        'Independent, measured geometry failures still require repair.'))
    comparison_policy_id: Literal['occt-confusion-v1'] = COMPARISON_POLICY_ID
    verification_scope: Literal['cad_geometry'] = 'cad_geometry'
    source_context: SourceContextV1 | None = None
    verification_notices: tuple[VerificationNoticeV1, ...] = ()

    @model_serializer(mode='wrap')
    def retain_existing_digest(self, handler):
        result = handler(self)
        if not self.manual_review_only:
            result.pop('manual_review_only', None)
        if self.source_context is None:
            result.pop('source_context', None)
        if not self.verification_notices:
            result.pop('verification_notices', None)
        return result

    @model_validator(mode='after')
    def provenance(self):
        if len({c.scope.restore_revision_id for c in self.checks if c.kind == 'unchanged_material'}) > 1:
            raise ValueError('Use a single baseline for all material checks. A full parent comparison covers all regions.')
        if self.manual_review_only and (not self.verification_limits or any(
                not s.strip() or s not in self.objective for s in self.verification_limits)):
            raise ValueError('manual review must quote the original requirement')
        if not any(c.required for c in self.checks) and not self.unresolved and not self.verification_limits:
            raise ValueError('acceptance requires explicit criteria or unresolved requirements')
        if len({c.check_id for c in self.checks}) != len(self.checks):
            raise ValueError('acceptance check IDs must be unique')
        for check in self.checks:
            if check.source_kind != 'assumption' and check.source_quote not in self.objective:
                raise ValueError(f'checks.{check.check_id}.source_quote is absent from objective')
        if self.source_context:
            for ref in (*self.source_context.design_requests, *self.source_context.external_references):
                if ref.source_quote not in self.objective:
                    raise ValueError('source context quote is absent from objective')
        for notice in self.verification_notices:
            if any(ref.source_quote not in self.objective for ref in notice.source_refs):
                raise ValueError('verification notice quote is absent from objective')
        grouped = [c.model_dump(mode='json') for c in self.checks if c.hole_group is not None]
        if grouped:
            population_pools(grouped)
        return self

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(mode='json'), ensure_ascii=False,
            sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _default_legacy_version(value):
    if isinstance(value, dict) and 'schema_version' not in value:
        return {'schema_version': 'engineering-acceptance.v1', **value}
    return value


VersionedAcceptance = Annotated[Union[AcceptanceContract, AcceptanceContractV2],
    Field(discriminator='schema_version'), BeforeValidator(_default_legacy_version)]


def decode_acceptance(value):
    if isinstance(value, (AcceptanceContract, AcceptanceContractV2)):
        return value
    # Old fixtures and stored v1 objects may omit the version's default.
    if isinstance(value, dict) and 'schema_version' not in value:
        return AcceptanceContract.model_validate(value)
    return TypeAdapter(VersionedAcceptance).validate_python(value)
