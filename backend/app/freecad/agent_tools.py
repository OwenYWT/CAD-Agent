"""Agent tool wire contract for the durable FreeCAD workflow.

Reads run against the release catalog or a verified workflow checkpoint. The
execute call is deliberately *deferred*: generation persists its arguments and
the existing fenced CAD activity executes them. Planning never emits a successful
execution result, and model arguments cannot select tenants, storage or approvals.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.freecad.api_catalog import CapabilityQuery, ModuleNotMeasured, query_capabilities
from app.freecad.contracts import (
    DocumentExportArgs, FreeCADAPIArgs, FreeCADOperation, FreeCADOperationPlan,
    ObjectName, OperationId, capability_schemas,
)
from app.freecad.inspection import InspectionRequest, inspect_state
from app.contracts.constraint_patch import ConstraintPatch
from app.contracts.profile_patch import ProfilePatch
from app.contracts.cut_patch import CutPatch


OperationAction = FreeCADOperation.model_fields["action"].annotation


class OperationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: OperationAction


EXECUTE_TOOL = "freecad_execute"
API_EXECUTE_TOOL = "freecad_execute_api"
CONSTRAINT_PATCH_TOOL = 'freecad_patch_constraints'
FAILURE_INSPECTION_TOOL = 'freecad_inspect_failure'
PROFILE_PATCH_TOOL = 'freecad_patch_profile'
CUT_PATCH_TOOL = 'freecad_patch_cut'


class NativeExecutionRequest(FreeCADAPIArgs, DocumentExportArgs):
    """One program and the specific final objects to export."""
    objects: tuple[ObjectName, ...] = Field(min_length=1)
    document_name: ObjectName = "Model"
    execution_mode: Literal["final", "checkpoint"] = "final"
    op_id: OperationId = "build"
    export_id: OperationId = "export"


def execution_plan(name: str, arguments: dict, *, selected: bool = False) -> FreeCADOperationPlan:
    """Compile tool envelopes into the unchanged, fenced runtime plan contract."""
    if selected and name == API_EXECUTE_TOOL:
        raise ValueError("Selected edits require freecad_execute with scoped typed operations.")
    if name == EXECUTE_TOOL:
        operations = arguments.get('operations')
        if isinstance(operations, (list, tuple)) and any(
            isinstance(op, dict) and op.get('action') == 'api.execute' for op in operations
        ):
            if selected:
                raise ValueError("Selected edits require typed operations only. Omit document.export objects.")
            raise ValueError(
                'freecad_execute accepts typed operations only. sketch.create creates its Body '
                'when absent. For a native program use freecad_execute_api with source and '
                'objects fields; do not mix Python and typed operations in one transaction.'
            )
        return FreeCADOperationPlan.model_validate(arguments)
    if name == API_EXECUTE_TOOL:
        request = NativeExecutionRequest.model_validate(arguments)
        return FreeCADOperationPlan.model_validate({
            'document_name': request.document_name, 'execution_mode': request.execution_mode,
            'operations': [
                {'op_id': request.op_id, 'action': 'api.execute',
                 'args': request.model_dump(mode='json', include=set(FreeCADAPIArgs.model_fields))},
                {'op_id': request.export_id, 'action': 'document.export',
                 'args': request.model_dump(mode='json', include=set(DocumentExportArgs.model_fields))},
            ],
        })
    raise ValueError(f'unknown FreeCAD execution tool: {name}')


class FailureInspection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fields: list[Literal['constraints', 'geometry', 'construction', 'planned_constraints', 'solver', 'references']] = Field(min_length=1, max_length=6)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=16, ge=1, le=64)


def read_failure(arguments, context):
    request = FailureInspection.model_validate(arguments)
    sketch = next(s for s in context['snapshot']['sketches'] if s['name'] == context['sketch'])
    fields = {'constraints': sketch['constraints'], 'geometry': sketch['geometry'],
              'construction': context['construction_geometry'], 'planned_constraints': context['planned_constraints'],
              'solver': sketch['solver'], 'references': context['snapshot']['references']}
    result = {key: context[key] for key in ('sketch', 'plan_hash', 'checkpoint_hash', 'diagnostic_hash')}
    result.update(source='verified_failure_diagnostic_and_frozen_construction', valid_checkpoint=False)
    for field in request.fields:
        value = fields[field]
        result[field] = {'items': value[request.offset:request.offset + request.limit],
                        'total': len(value), 'offset': request.offset,
                        'next_offset': request.offset + request.limit if request.offset + request.limit < len(value) else None} if isinstance(value, list) else value
    return result


def missing_failure_inspection(context, inspections):
    """Proposals must account for both observed and not-yet-executed constraints."""
    native = next(s for s in context['snapshot']['sketches'] if s['name'] == context['sketch'])
    totals = {'constraints': len(native['constraints']), 'construction': len(context['construction_geometry']),
              'planned_constraints': len(context['planned_constraints'])}
    missing = []
    results = [item['result'] for item in inspections]
    for field, total in totals.items():
        seen = set()
        for result in results:
            if field in result:
                page = result[field]
                seen.update(range(page['offset'], page['offset'] + len(page['items'])))
        gap = next((index for index in range(total) if index not in seen), None)
        if gap is not None:
            missing.append({'fields': [field], 'offset': gap, 'limit': min(64, total - gap)})
    if not any('solver' in result for result in results):
        missing.append({'fields': ['solver']})
    return missing
_READS = {
    "freecad_discover": (CapabilityQuery,
        "Look up Python APIs, document object types, commands and workbenches. "
        "For document.addObject type IDs such as App::VarSet use category=object_type, module=App, symbol=VarSet. "
        "Registration and discovery do not verify functionality."),
    "freecad_describe_operation": (OperationQuery, "Read the exact argument schema for a typed modeling operation before using it."),
    "freecad_inspect": (InspectionRequest, "Read properties, constraints, geometry, topology and native references from the verified current document checkpoint. The references field publishes selectors for the same native edge/face after parameter edits; use only returned selectors. global_placement is a row-major 4x4 matrix mapping object-local geometry to world coordinates; unavailable measurements remain unknown."),
}


def tool_schemas(*, has_document: bool, selected: bool = False, constraint_repair: bool = False,
                 profile_repair: bool = False, cut_repair: bool = False,
                 required_formats: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    if constraint_repair:
        return [{'type': 'function', 'function': {'name': name, 'description': description,
                 'parameters': model.model_json_schema()}} for name, model, description in (
            (FAILURE_INSPECTION_TOOL, FailureInspection,
             'Inspect the actual failed sketch, logical constraint identities, execution progress and frozen construction inputs. Failure evidence is not a valid checkpoint.'),
            (CONSTRAINT_PATCH_TOOL, ConstraintPatch,
             'Propose only constraint additions, replacements or deletions on the diagnosed sketch. Use logical IDs, never native ordinals. Backend verifies authority, mathematical relationships and native parameter behavior; a proposal is not successful execution.'))]
    if profile_repair or cut_repair:
        patch_tool = (CUT_PATCH_TOOL, CutPatch,
            'Repair only the failed cut direction or, when backend-authorized, its private sketch placement. '
            'Use the supplied source hash and failed operation ID. The backend preserves dimensions, '
            'every other operation and exports; execution and independent acceptance follow.') if cut_repair else (
            PROFILE_PATCH_TOOL, ProfilePatch,
            'Replace only the diagnosed sketch boundary geometry and constraints. Use the supplied baseline hashes. '
            'Do not include sketch.create, features or exports: the backend preserves them and compiles the full transaction. '
            'Execution, parameter coupling checks and frozen engineering acceptance follow the proposal.')
        return [{'type': 'function', 'function': {'name': name, 'description': description,
                 'parameters': model.model_json_schema()}} for name, model, description in (
            ('freecad_describe_operation', OperationQuery, 'Read a typed operation argument schema.'),
            patch_tool)]
    specs = [
        (name, model, description) for name, (model, description) in _READS.items()
        if has_document or name != "freecad_inspect"
    ]
    deferred = (
        "The durable workflow executes this call after persisting its arguments, then independently "
        "checks the artifacts. This does not approve, commit, or certify fit. No user confirmation fields are accepted.")
    specs.extend([
        (EXECUTE_TOOL, FreeCADOperationPlan,
         "Build a candidate using typed operations only, ending with document.export. "
         "sketch.create creates the named PartDesign::Body if absent. "
         "api.execute is not accepted here; use freecad_execute_api for native programs. " + deferred),
        (API_EXECUTE_TOOL, NativeExecutionRequest,
         "Build or edit freely with the installed FreeCAD Python APIs. "
         "Submit Python in source and select final objects by internal Name. "
         "This compiles to exactly api.execute followed by document.export; typed operations cannot be mixed in. "
         "Selected-feature edits require scoped typed operations. " + deferred),
    ])
    tools = []
    for name, model, description in specs:
        if selected and name == API_EXECUTE_TOOL:
            continue
        if selected and name == EXECUTE_TOOL:
            description = ("Use typed operations within the selection. End with document.export "
                           "with formats only. Omit objects to preserve export roots. " + deferred)
        schema = model.model_json_schema()
        if required_formats and name in {API_EXECUTE_TOOL, EXECUTE_TOOL}:
            description += f' For final delivery explicitly include exactly these formats: {list(required_formats)}.'
            if name == API_EXECUTE_TOOL:
                formats = schema['properties']['formats']
                formats.pop('default', None)
                formats['items']['enum'] = list(required_formats)
                formats['description'] = 'All required export formats for final delivery. Checkpoints may use a subset.'
                schema['required'].append('formats')
        if name == EXECUTE_TOOL:
            # The persisted/runtime v1 contract still accepts retained native plans.
            # Only this Agent tool's public action set is narrowed.
            schema['$defs']['FreeCADOperation']['properties']['action']['enum'].remove('api.execute')
        tools.append({'type': 'function', 'function': {
            'name': name, 'description': description, 'parameters': schema}})
    return tools


def discover_capabilities(query: CapabilityQuery) -> dict:
    """Return a recoverable read miss without masking catalog integrity errors."""
    try:
        return query_capabilities(query)
    except ModuleNotMeasured:
        return {
            "category": query.category, "status": "module_not_found", "entries": [],
            "hint": "Omit module to list measured Python modules. For Namespace::Type use category=object_type.",
        }


def read_tool(name: str, arguments: dict, *, state: dict | None) -> dict:
    if name not in _READS:
        raise ValueError(f"unknown FreeCAD read tool: {name}")
    args = _READS[name][0].model_validate(arguments)
    if name == "freecad_discover":
        return discover_capabilities(args)
    if name == "freecad_describe_operation":
        return {"action": args.action, "parameters": capability_schemas()[args.action]}
    if state is None:
        raise ValueError("document inspection requires a verified checkpoint")
    return inspect_state(state, args)
