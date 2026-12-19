"""Small model-facing design proposal, compiled to the existing frozen CAD plan."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.requirement_basis import has_2d_output_intent, plate_dimension_keys
from app.contracts.acceptance_comparison import compare_measurement
from app.contracts.geometry_request import is_whole_world_scope
from app.validation.requirement_binding import append_feature_checks, explicit_extents, quoted_target_matches


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid')
    quote: str = Field(min_length=1, description='Verbatim substring of one user input.')
    dimension: Literal['x', 'y', 'z', 'solids']
    value: float = Field(gt=0, allow_inf_nan=False)


class SolidDesign(BaseModel):
    model_config = ConfigDict(extra='forbid')
    description: str = Field(min_length=1)
    part_type: str = 'custom'
    dimensions: dict[str, float] = {}
    features: list[str] = []
    assumptions: list[str] = []
    targets: list[Target] = []
    review_quotes: list[str] = []


def design_prompt(records, *, extracted=None):
    # A compound quote can still mention a retired diameter or one axis of an
    # old triplet. Show the resolved property, not all numbers in its quote.
    checks = ', '.join(f"{r['property']} {r['comparison']}" for r in records.values())
    if extracted and extracted.get('bore_exclusions'):
        checks += ''.join(f", {'through' if through else 'blind'} bore count=0"
                          for _, _, through in extracted['bore_exclusions'])
    if extracted:
        checks += ''.join(f", bore {fields}" for fields in extracted.get('bore_updates', {}).values())
    return """Plan in the user's language. Use lookup_standard_part if needed and ask_design_question
only for a blocking decision. Otherwise submit_cad_plan. Use assembly for separate parts,
profile_2d for DXF only. Leave construction and calculations to the FreeCAD Python turn.
Apply explicit revisions only to the affected requirement. Ask about unresolved conflicts.
Preserve exclusions, counts per feature, local sizes, placement, precision and direction in features.
Separate assumptions. For targets quote explicit overall x/y/z extents in mm or total solid
count only. Omit guesses, ranges and local sizes. In review_quotes copy verbatim any critical
geometric condition needing manual review beyond STEP sizes, analytic features and placement.
Current sourced requirements: """ + (checks or 'none')


def compile_design(proposal, sources, records, contract, *, extracted=None):
    design = SolidDesign.model_validate(proposal)
    design.part_type = design.part_type.lower()
    extracted = extracted or {}
    if design.part_type == 'profile_2d':
        if not has_2d_output_intent(contract['objective']):
            raise ValueError('A 3D design requires a solid part or assembly.')
        return design.model_dump(exclude={'targets', 'assumptions', 'review_quotes'})
    # The provider owns construction. Report a conflict to the planner's
    # correction turn before dispatch, without rewriting the submitted design.
    names = {name.lower(): name for name in design.dimensions}
    keys = plate_dimension_keys(names) if design.part_type == 'plate' else (
        ('length', 'width', 'height') if design.part_type == 'box' else None)
    checks = []
    for ref, row in records.items():
        if (keys and ref in extracted.get('revised_ids', ()) and is_whole_world_scope(row['scope'])
                and row['kind'] == 'overall_dimension' and row['comparison']['op'] == 'eq'):
            axis = row['scope'].get('axis')
            if axis in ([1, 0, 0], [0, 1, 0], [0, 0, 1]):
                key = names.get(keys[axis.index(1)])
                if key and compare_measurement(row['comparison'], [design.dimensions[key]], 1e-7)['outcome'] != 'passed':
                    raise ValueError(
                        f"dimensions.{key}={design.dimensions[key]:g} mm conflicts with the confirmed edit "
                        f"「{row['source_quote']}」 ({row['comparison']['value']:g} mm). "
                        "Use the latest value for this property and preserve independent requirements.")
        checks.append(dict(check_id=str(len(checks)), binding_ref=ref, description=row['property'],
                           **{key: row[key] for key in ('source_kind', 'source_quote', 'kind', 'comparison',
                                                       'scope', 'hole_group') if key in row}))
    targets = []
    if design.part_type != 'assembly':
        for source in sources:
            for axis, value, quote in explicit_extents(source, sources):
                if (axis in 'xy' and extracted.get('outer_source', source['source_input_id']) != source['source_input_id']
                        and ('外径' in quote or '直径' in quote or 'diameter' in quote.lower())):
                    continue
                targets.append((source, Target(dimension=axis, quote=quote, value=value)))
    targets.extend((None, target) for target in design.targets)
    # Supplemental targets must not reinstate a retired or component-only dimension
    # as a required measurement of the entire assembly.
    excluded = [*extracted.get('superseded', ()), *(
        row for row in extracted.get('requirements', ())
        if row['requirement_id'] in extracted.get('component_dimensions', {}))]
    for source, target in targets:
        count = target.dimension == 'solids'
        scope = {} if count else {'axis': [int(axis == target.dimension) for axis in 'xyz']}
        kind = 'solid_count' if count else 'overall_dimension'
        if not count and any(row['scope'].get('axis') == scope['axis']
                             and (row['source_quote'].strip() in target.quote or target.quote in row['source_quote'])
                             for row in excluded):
            continue
        if any(c['kind'] == kind and c['scope'].get('axis') == scope.get('axis')
               and is_whole_world_scope(c['scope']) for c in checks):
            continue  # Server-owned ranges, tolerances and nominal values take precedence.
        source = source or next((s for s in sources if target.quote in s['text'] and
                       quoted_target_matches(s['text'], target.quote, target.value, sources, dimension=target.dimension)), None)
        if not source:
            raise ValueError(f'Quote the exact original input including the value for {target.dimension}')
        checks.append(dict(check_id=f'm{len(checks)}', binding_ref=source['source_input_id'],
                           source_quote=target.quote, source_kind=source['source_kind'],
                           kind=kind, description=target.quote, scope=scope,
                           comparison=dict(op='eq', value=target.value, unit='count' if count else 'mm')))
    append_feature_checks(checks, sources, records, extracted, revisions_only=design.part_type == 'assembly')
    review = [quote for quote in design.review_quotes if quote.strip() and any(quote in s['text'] for s in sources)]
    if checks and review and not contract.get('verification_limits'):
        contract = {**contract, 'manual_review_only': True}
    if not checks:
        review.append('仅验证了有效实体，具体形态需人工核对。')
        # The request is for solid output. Check material existence without
        # presenting a guessed size or a component count as a user requirement.
        source = sources[0]
        checks.append(dict(check_id='solid-output', kind='solid_count',
                           binding_ref=source['source_input_id'], source_kind=source['source_kind'],
                           source_quote=source['text'], description='三维输出含有效实体，具体形态需审阅',
                           comparison=dict(op='ge', lower=1, unit='count')))
    if review:
        contract = {**contract, 'verification_limits': list(dict.fromkeys([*contract.get('verification_limits', ()), *review]))}
    return {
        'description': design.description, 'part_type': design.part_type,
        'dimensions': design.dimensions, 'features': design.features,
        'design_brief': {'assumptions': design.assumptions, 'acceptance': {**contract, 'checks': checks},
                         'acceptance_criteria': design.features},
    }
