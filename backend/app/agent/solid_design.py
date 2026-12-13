"""Small model-facing design proposal, compiled to the existing frozen CAD plan."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.geometry_request import is_whole_world_scope
from app.validation.requirement_binding import quoted_target_matches, feature_requirements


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


def has_2d_output_intent(objective: str) -> bool:
    lowered = objective.lower()
    return any(marker in lowered for marker in ("dxf", "svg", "2d", "二维", "profile"))


def design_prompt(records):
    checks = ', '.join(f"{r['kind']} ({r['source_quote']})" for r in records.values())
    return """Summarize the requested 3D design briefly. Leave construction and calculations to the CAD tool turn.
Use lookup_standard_part for needed references. Ask a concise ask_design_question only for missing
decisions that prevent a useful design. Otherwise submit_cad_plan in the user's language.
Use part_type=assembly for separate components or profile_2d for an explicit 2D-only DXF request.
Describe features and critical tests concisely,
including local dimensions, placement, relationships and exclusions. State reversible assumptions.
The next turn can write and run FreeCAD Python and check these features on the actual shape.
For additional independent STEP tests, targets are ONLY the final whole model extents x,y,z
in mm and the requested total number of solids. Quote the user's words including the value.
Omit targets when unspecified. Never substitute a feature dimension, range or assumption.
Preserve all other requirements in features. Export, file integrity and
the scope of independent verification are handled by the server.
Server measurements already supplied: """ + (checks or 'none')


def compile_design(proposal, sources, records, contract):
    design = SolidDesign.model_validate(proposal)
    if design.part_type == 'profile_2d':
        if not has_2d_output_intent(contract['objective']):
            raise ValueError('A 3D design requires a solid part or assembly.')
        return design.model_dump(exclude={'targets', 'assumptions'})
    checks = []
    for ref, row in records.items():
        checks.append(dict(check_id=str(len(checks)), binding_ref=ref, description=row['property'],
                           **{key: row[key] for key in ('source_kind', 'source_quote', 'kind', 'comparison',
                                                       'scope', 'hole_group') if key in row}))
    for target in design.targets:
        count = target.dimension == 'solids'
        scope = {} if count else {'axis': [int(axis == target.dimension) for axis in 'xyz']}
        kind = 'solid_count' if count else 'overall_dimension'
        if any(c['kind'] == kind and c['scope'].get('axis') == scope.get('axis')
               and is_whole_world_scope(c['scope']) for c in checks):
            continue  # Server-owned ranges, tolerances and nominal values take precedence.
        source = next((s for s in sources if target.quote in s['text'] and
                       quoted_target_matches(s['text'], target.quote, target.value, sources, dimension=target.dimension)), None)
        if not source:
            raise ValueError(f'Quote the exact original input including the value for {target.dimension}')
        checks.append(dict(check_id=f'm{len(checks)}', binding_ref=source['source_input_id'],
                           source_quote=target.quote, source_kind=source['source_kind'],
                           kind=kind, description=target.quote, scope=scope,
                           comparison=dict(op='eq', value=target.value, unit='count' if count else 'mm')))
    if design.part_type != 'assembly':
        for source in sources:
            for quote, pattern in feature_requirements(source, records, sources):
                checks.append(dict(check_id=f'f{len(checks)}', kind='feature_pattern', pattern=pattern,
                                   binding_ref=source['source_input_id'], source_kind=source['source_kind'],
                                   description=quote, source_quote=quote,
                                   comparison=dict(op='eq', value=1, unit='count')))
    if not checks:
        # The request is for solid output. Check material existence without
        # presenting a guessed size or a component count as a user requirement.
        source = sources[0]
        checks.append(dict(check_id='solid-output', kind='solid_count',
                           binding_ref=source['source_input_id'], source_kind=source['source_kind'],
                           source_quote=source['text'], description='三维输出含有效实体，具体形态需审阅',
                           comparison=dict(op='ge', lower=1, unit='count')))
    return {
        'description': design.description, 'part_type': design.part_type,
        'dimensions': design.dimensions, 'features': design.features,
        'design_brief': {'assumptions': design.assumptions, 'acceptance': {**contract, 'checks': checks},
                         'acceptance_criteria': design.features},
    }
