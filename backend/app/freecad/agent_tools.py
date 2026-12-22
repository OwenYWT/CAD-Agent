"""Agent tool wire contract for the durable FreeCAD workflow.

Reads run against the release catalog or a verified workflow checkpoint. The
execute call is deliberately *deferred*: generation persists its arguments and
the existing fenced CAD activity executes them. Planning never emits a successful
execution result, and model arguments cannot select tenants, storage or approvals.
"""
from __future__ import annotations

import json
from importlib.metadata import entry_points
from functools import lru_cache
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.config import settings

from app.freecad.api_catalog import CapabilityQuery, ModuleNotMeasured, query_capabilities
from app.freecad.contracts import (
    DocumentExportArgs, FreeCADAPIArgs, FreeCADOperation, FreeCADOperationPlan,
    ObjectName, OperationId, capability_schemas,
)
from app.freecad.inspection import InspectionRequest, inspect_state
from app.freecad.parameter_probe import PROBE_TOOL, ParameterProbe
from app.freecad.selection import selected_action_restriction
from app.contracts.constraint_patch import ConstraintPatch
from app.contracts.profile_patch import ProfilePatch
from app.contracts.cut_patch import CutPatch


OperationAction = FreeCADOperation.model_fields["action"].annotation


class OperationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: OperationAction | None = None
    actions: tuple[OperationAction, ...] = Field(default=(), min_length=1, max_length=8)

    @model_validator(mode="after")
    def one_query(self):
        if (self.action is None) == (not self.actions) or len(self.model_fields_set) != 1:
            raise ValueError("Supply either action or actions")
        if len(set(self.actions)) != len(self.actions):
            raise ValueError("List each action once")
        return self

    @classmethod
    def tool_schema(cls):
        schema = cls.model_json_schema()
        fields = schema["properties"]
        # Preserve the single-action enum consumed by existing clients.
        fields["action"] = fields["action"]["anyOf"][0]
        fields["actions"].pop("default", None)
        schema.update(minProperties=1, maxProperties=1)
        fields["actions"]["uniqueItems"] = True
        if not settings.freecad_allow_programs:
            for field in (fields["action"], fields["actions"]["items"]):
                field["enum"].remove("api.execute")
        return schema


_DESCRIBE = ("Read argument schemas, effects and scope restrictions. Send all missing actions together "
             "in actions (1 to 8), or use action for one. Reuse prior tool replies for known arguments.")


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
    if name == API_EXECUTE_TOOL and not settings.freecad_allow_programs:
        raise ValueError("freecad_program_disabled: use typed FreeCAD operations")
    if selected and name == API_EXECUTE_TOOL:
        raise ValueError("Selected edits require freecad_execute with scoped typed operations.")
    if name == EXECUTE_TOOL:
        operations = arguments.get('operations')
        if isinstance(operations, (list, tuple)) and any(
            isinstance(op, dict) and op.get('action') == 'api.execute' for op in operations
        ):
            if not settings.freecad_allow_programs:
                raise ValueError("freecad_program_disabled: use typed FreeCAD operations")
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
@dataclass(frozen=True)
class AgentTool:
    """A trusted handler can observe a snapshot or propose a typed transaction."""
    model: type[BaseModel]
    description: str
    handler: Callable[..., dict]
    requires_document: bool = True
    submits_plan: bool = False

    def invoke(self, arguments, *, state, required_formats, patch_tool=None):
        if self.requires_document and state is None:
            raise ValueError("document inspection requires a verified checkpoint")
        args = self.model.model_validate(arguments)
        return self.handler(args, state=deepcopy(state), patch_tool=patch_tool, required_formats=required_formats)


def _native_arguments(required_formats: tuple[str, ...]) -> dict:
    schema = NativeExecutionRequest.model_json_schema()
    if required_formats:
        formats = schema['properties']['formats']
        formats.pop('default', None)
        formats['items']['enum'] = list(required_formats)
        formats['description'] = 'All required export formats for final delivery. Checkpoints may use a subset.'
        schema['required'].append('formats')
    return schema


def tool_schemas(*, registry=None, has_document: bool, selected: bool = False, constraint_repair: bool = False,
                 probe_units: dict[str, str | None] | None = None,
                 native_trials: set[str] | None = None,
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
                 'parameters': OperationQuery.tool_schema() if model is OperationQuery else model.model_json_schema()}}
                for name, model, description in (
            ('freecad_describe_operation', OperationQuery, _DESCRIBE),
            patch_tool)]
    registry = tool_registry() if registry is None else registry
    specs = [
        (name, tool.model, tool.description)
        for name, tool in registry.items()
        if has_document or not tool.requires_document
    ]
    if (probe_units or native_trials) and has_document:
        specs.append((PROBE_TOOL, ParameterProbe,
            "Try up to four sets of the listed edits on independent copies "
            "of this document in one call. Measure bounds, volume, cylindrical faces and optional distance. "
            "One batch per base. No edits persist. Read probe_feedback, then submit the desired edits separately. "
            "These observations never constitute approval or prove physical fit."))
    deferred = (
        "The durable workflow executes this call after persisting its arguments, then independently "
        "checks the artifacts. This does not approve, commit, or certify fit. No user confirmation fields are accepted.")
    specs.extend([
        (EXECUTE_TOOL, FreeCADOperationPlan,
         "Build a candidate using typed operations. Each item has only op_id, action and args. "
         "End with document.export. Put formats and objects inside its args. "
         "sketch.create creates the named PartDesign::Body if absent. "
         "Submit typed operations only. " + deferred),
        (API_EXECUTE_TOOL, NativeExecutionRequest,
         "Use installed FreeCAD Python APIs when typed operations cannot express the construction. "
         "Submit Python in source and select final objects by internal Name. "
         "This compiles to exactly api.execute followed by document.export; typed operations cannot be mixed in. "
         "Selected-feature edits require scoped typed operations. " + deferred),
    ])
    tools = []
    for name, model, description in specs:
        typed_extension = name in registry and registry[name].submits_plan
        if typed_extension:
            description += ' Propose typed operations. ' + deferred
        if (selected or not settings.freecad_allow_programs) and name == API_EXECUTE_TOOL:
            continue
        if selected and name == EXECUTE_TOOL:
            description = ("Use typed operations within the selection. Only the exact upstream_parameter_id "
                           "in the frozen selection, if present, additionally permits property.set. End with document.export "
                           "with formats only. Omit objects to preserve export roots. " + deferred)
        if name == "freecad_describe_operation":
            schema = OperationQuery.tool_schema()
        elif name == API_EXECUTE_TOOL:
            schema = _native_arguments(required_formats)
        else:
            schema = model.model_json_schema()
        if name == PROBE_TOOL:
            variants = schema["$defs"]["ProbeCase"]["properties"]["updates"]["items"]
            schemas = _release_schemas() if native_trials else {}
            allowed = {schemas[action]["title"] for action in native_trials or ()}
            if probe_units:
                allowed.add("ProbeUpdate")
            variants["anyOf"] = [ref for ref in variants["anyOf"] if ref["$ref"].split("/")[-1] in allowed]
            for key in set(schema["$defs"]) - allowed - {"ProbeCase"}:
                del schema["$defs"][key]
        if name == PROBE_TOOL and probe_units:
            # Keep large documents usable without claiming a partial list is exhaustive.
            ids = schema["$defs"]["ProbeUpdate"]["properties"]["parameter_id"]
            drivers = list(probe_units)[:48]
            complete = len(drivers) == len(probe_units)
            if complete:
                ids["enum"] = drivers
            ids["description"] = (
                "Use exact editable driver IDs only. Ordinary properties and nested paths are not drivers. "
                + ("Allowed IDs and units: " if complete else "First 48 IDs and units: ")
                + json.dumps({key: probe_units[key] for key in drivers}, ensure_ascii=False))
        if required_formats and (typed_extension or name in {API_EXECUTE_TOOL, EXECUTE_TOOL}):
            description += f' For final delivery explicitly include exactly these formats: {list(required_formats)}.'
        if name == EXECUTE_TOOL:
            # The persisted/runtime v1 contract still accepts retained native plans.
            # Only this Agent tool's public action set is narrowed.
            schema['$defs']['FreeCADOperation']['properties']['action']['enum'].remove('api.execute')
            schema['$defs']['FreeCADOperation']['properties']['args']['description'] = (
                "Arguments for this action only. Call freecad_describe_operation for its schema. "
                "For document.export put formats, optional objects and basename here.")
        tools.append({'type': 'function', 'function': {
            'name': name, 'description': description, 'parameters': schema}})
    return tools


def discover_capabilities(query: CapabilityQuery, **_) -> dict:
    """Return a recoverable read miss without masking catalog integrity errors."""
    try:
        return query_capabilities(query)
    except ModuleNotMeasured:
        return {
            "category": query.category, "status": "module_not_found", "entries": [],
            "hint": "Omit module to list measured Python modules. For Namespace::Type use category=object_type.",
        }


@lru_cache(maxsize=1)
def _release_schemas():
    # Only immutable release information may cross document or task boundaries.
    return capability_schemas()


def _describe_operation(args, *, state, patch_tool, required_formats):
    def describe(action):
        return _action_description(action, state, patch_tool, required_formats)
    if args.actions:
        return {"operations": [describe(action) for action in args.actions]}
    return describe(args.action)


def _action_description(action, state, patch_tool, required_formats):
    if action == 'api.execute' and not settings.freecad_allow_programs:
        return {"action": action, "execution_tool": None, "restriction": "freecad_program_disabled"}
    reason = (f"Read-only reference during repair. Only {patch_tool} can submit a change."
              if patch_tool else selected_action_restriction(action, state or {}))
    return {
        "action": action,
        "parameters": _native_arguments(required_formats) if action == "api.execute" else deepcopy(_release_schemas()[action]),
        "execution_tool": None if reason else API_EXECUTE_TOOL if action == "api.execute" else EXECUTE_TOOL,
        "restriction": reason, "target_validation_required": True,
        "effect": {"document.inspect": "read", "document.export": "export"}.get(action, "edit"),
    }


def _inspect(args, *, state, **_):
    return inspect_state(state, args)


AGENT_TOOLS = {
    "freecad_discover": AgentTool(CapabilityQuery,
        "Look up Python APIs, document object types, commands and workbenches. "
        "For document.addObject type IDs such as App::VarSet use category=object_type, module=App, symbol=VarSet. "
        "Registration and discovery do not verify functionality.", discover_capabilities, False),
    "freecad_describe_operation": AgentTool(OperationQuery, _DESCRIBE, _describe_operation, False),
    "freecad_inspect": AgentTool(InspectionRequest, "Request fields=['inventory'] alone without objects to find omitted names. "
        "For named objects inspect parameters, expressions, properties, constraints, geometry, topology and native references. "
        "Page by offset and limit up to the recorded count. Use only returned edge/face selectors. "
        "global_placement is a row-major 4x4 matrix from object-local to world. Unavailable measurements remain unknown.", _inspect),
}


@lru_cache
def installed_tools(enabled: tuple[str, ...]) -> dict[str, AgentTool]:
    """Only operator-enabled Python packages can extend a worker's tool catalog."""
    if not enabled:
        return {}
    entries = entry_points(group="wordswave.freecad_tools")
    reserved = {EXECUTE_TOOL, API_EXECUTE_TOOL, PROBE_TOOL, CONSTRAINT_PATCH_TOOL,
                PROFILE_PATCH_TOOL, CUT_PATCH_TOOL, FAILURE_INSPECTION_TOOL}
    tools = {}
    for name in enabled:
        matches = entries.select(name=name)
        if len(matches) != 1 or name in reserved or name in AGENT_TOOLS or name in tools:
            raise ValueError(f"Missing or conflicting FreeCAD tool entry point: {name}")
        tool = matches[name].load()
        if not isinstance(tool, AgentTool):
            raise TypeError(f"FreeCAD tool {name} must export an AgentTool")
        tools[name] = tool
    return tools


def tool_registry() -> dict[str, AgentTool]:
    """Snapshot the same enabled tools for discovery and dispatch."""
    return AGENT_TOOLS | installed_tools(settings.freecad_tool_extensions)


def read_tool(name: str, arguments: dict, *, state: dict | None, patch_tool: str | None = None,
              required_formats: tuple[str, ...] = (), registry=None) -> dict:
    tool = (tool_registry() if registry is None else registry).get(name)
    if tool is None or tool.submits_plan:
        raise ValueError(f"unknown FreeCAD read tool: {name}")
    return tool.invoke(arguments, state=state, required_formats=required_formats, patch_tool=patch_tool)
