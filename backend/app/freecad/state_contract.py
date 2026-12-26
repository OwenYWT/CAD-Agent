"""Validated host-side contract for immutable FreeCAD state artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.object_store import get_object
from app.parameters import CADParameter
from app.freecad.contracts import FreeCADOperationPlan
from app.freecad.operation_identity import scope_plan_to_base
from app.freecad.inspection import constraint_expression_bindings


_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")
_PROPERTY_UNITS = {
    "App::PropertyLength": "mm",
    "App::PropertyDistance": "mm",
    "App::PropertyQuantityConstraint": "mm",
    "App::PropertyAngle": "deg",
    "App::PropertyFloat": None,
    "App::PropertyInteger": None,
    "App::PropertyIntegerConstraint": None,
}


class ParameterStateError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_assembly_action(action, args, objects):
    """Check against the document as it exists at this point in the transaction."""
    name = args['object']
    if action == 'assembly.instance':
        source = objects.get(args['source'])
        if (name in objects or not source or source['type_id'] not in {
                'PartDesign::Body','Part::Feature','PartDesign::Feature'} or
                ('shape' in source and not (source['shape'] or {}).get('solids'))):
            raise ParameterStateError('native_edit_invalid', '实例名称已存在或来源不是当前版本的实体部件')
        objects[name] = {'type_id': 'App::Link'}
    elif objects.get(name, {}).get('type_id') != 'App::Link':
        links = [key for key, obj in objects.items() if obj.get('type_id') == 'App::Link']
        raise ParameterStateError('native_edit_invalid',
            f"assembly.place 只能修改明确实例的位置。{name} 是 {objects.get(name, {}).get('type_id')}。"
            f"可选 App::Link 为 {links}。新位置请用 assembly.instance 并导出实例，或直接在目标坐标建模。")


def validate_assembly_plan(plan, state):
    objects = {obj['name']: obj for obj in (state or {}).get('objects', ())}
    for op in plan.operations:
        if op.action == 'sketch.create':
            objects.setdefault(op.args['body'], {'type_id': 'PartDesign::Body'})
        elif op.action in {'assembly.instance', 'assembly.place'}:
            validate_assembly_action(op.action, op.args, objects)


class FreeCADStateParameterV2(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=3, max_length=161)
    object_name: str
    property_name: str
    label: str = Field(min_length=1, max_length=500)
    group: str = Field(max_length=200)
    property_type: Literal[
        "App::PropertyLength",
        "App::PropertyDistance",
        "App::PropertyQuantityConstraint",
        "App::PropertyAngle",
        "App::PropertyFloat",
        "App::PropertyInteger",
        "App::PropertyIntegerConstraint",
    ]
    value: int | float
    unit: Literal["mm", "deg"] | None
    editable: bool
    minimum: int | float | None = None
    maximum: int | float | None = None
    step: int | float | None = None

    @field_validator("object_name", "property_name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if _NAME.fullmatch(value) is None:
            raise ValueError("parameter object/property name is not safe")
        return value

    @field_validator("value", "minimum", "maximum", "step")
    @classmethod
    def finite_numeric(cls, value: int | float | None):
        if value is None:
            return value
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError("parameter numeric value must be finite")
        return value

    @model_validator(mode="after")
    def consistent(self) -> "FreeCADStateParameterV2":
        if self.id != f"{self.object_name}.{self.property_name}":
            raise ValueError("parameter id does not match object/property")
        if self.unit != _PROPERTY_UNITS[self.property_type]:
            raise ValueError("parameter unit does not match property type")
        if self.property_type in {"App::PropertyInteger", "App::PropertyIntegerConstraint"} and float(self.value) % 1:
            raise ValueError("integer parameter value must be integral")
        if self.minimum is not None and self.maximum is not None:
            if float(self.minimum) > float(self.maximum):
                raise ValueError("parameter bounds are reversed")
        if self.step is not None and float(self.step) <= 0:
            raise ValueError("parameter step must be positive")
        return self

    def to_cad_parameter(self) -> CADParameter:
        return CADParameter(
            name=self.id,
            display_name=self.label,
            value=float(self.value),
            default_value=float(self.value),
            min=float(self.minimum) if self.minimum is not None else None,
            max=float(self.maximum) if self.maximum is not None else None,
            step=float(self.step) if self.step is not None else None,
            unit=self.unit,
            group=self.group or None,
            source="freecad",
            object_name=self.object_name,
            property_name=self.property_name,
            property_type=self.property_type,
        )


class FreeCADStateV2(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    schema_version: Literal["freecad-state.v2"]
    document: str
    object_count: int = Field(ge=0)
    root_objects: list[str]
    objects: list[dict[str, Any]]
    parameters: list[FreeCADStateParameterV2]

    @model_validator(mode="after")
    def unique_parameters(self) -> "FreeCADStateV2":
        identifiers = [parameter.id for parameter in self.parameters]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("FreeCAD state contains duplicate parameter IDs")
        if 'native_topology' in (self.model_extra or {}):
            from app.contracts.native_references import validate_catalog
            validate_catalog(self.model_extra['native_topology'])
        return self


async def read_verified_state_artifact(
    artifacts: list[dict[str, Any]],
    *,
    require_v2: bool = False,
    expected_sha256: str | None = None,
) -> tuple[dict[str, Any], str]:
    eligible = [row for row in artifacts if row.get("artifact_kind") == "state"]
    if len(eligible) != 1:
        raise ParameterStateError(
            "parameter_state_missing",
            "base revision must contain exactly one FreeCAD state artifact",
        )
    artifact = eligible[0]
    sha256 = str(artifact.get("sha256") or "")
    if expected_sha256 is not None and sha256 != expected_sha256:
        raise ParameterStateError(
            "parameter_state_stale",
            "parameter state hash differs from the committed revision",
        )
    payload = await get_object(str(artifact["object_key"]))
    if (
        len(payload) != int(artifact["size_bytes"])
        or hashlib.sha256(payload).hexdigest() != sha256
    ):
        raise ParameterStateError(
            "parameter_state_missing",
            "FreeCAD state artifact failed integrity verification",
        )
    try:
        state = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParameterStateError(
            "parameter_state_missing",
            "FreeCAD state artifact is not valid JSON",
        ) from exc
    if not isinstance(state, dict) or state.get("schema_version") not in {
        "freecad-state.v1",
        "freecad-state.v2",
    }:
        raise ParameterStateError(
            "parameter_state_missing",
            "FreeCAD state artifact has an unsupported schema",
        )
    if require_v2 and state.get("schema_version") != "freecad-state.v2":
        raise ParameterStateError(
            "parameter_state_missing",
            "structured parameter editing requires freecad-state.v2",
        )
    if state.get("schema_version") == "freecad-state.v2":
        state = FreeCADStateV2.model_validate(state).model_dump(mode="json")
    return state, sha256


def project_state_parameters(state: dict[str, Any]) -> list[CADParameter]:
    if state.get("schema_version") != "freecad-state.v2":
        return []
    validated = FreeCADStateV2.model_validate(state)
    return [parameter.to_cad_parameter() for parameter in validated.parameters]


class ObservedQuantity(NamedTuple):
    value: int | float
    unit: str
    object_type: str
    property_type: str
    bounds_error_mm: float = 0.0

    @property
    def signature(self):
        return self.unit, self.object_type, self.property_type


def observed_quantities(state):
    objects = {obj['name']: obj for obj in state.get('objects', []) if obj.get('is_valid') is True}
    quantities = {}
    for p in state.get('parameters', []):
        if p['object_name'] in objects:
            quantities[p['id']] = ObservedQuantity(
                p['value'], p['unit'], objects[p['object_name']]['type_id'], p['property_type'])
    for name, obj in objects.items():
        shape = obj.get('shape') or {}
        bounds = shape.get('bounds_mm')
        if not bounds or not shape.get('solids') or any(
            len(bounds.get(end, [])) != 3 or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in bounds[end])
            for end in ('min', 'max')
        ):
            continue
        for i, axis in enumerate('XYZ'):
            lo, hi = bounds['min'][i], bounds['max'][i]
            length = hi - lo
            # Translation can cancel a rotated coordinate, leaving an endpoint
            # near zero. Propagate three half spacings for the rotated
            # coordinate at the part scale, then account for translation
            # and the OCCT box expansion at their own coordinate scales.
            transform_error = 3 * math.ulp(length) / 2
            low_error = 1e-7 + transform_error + (math.ulp(lo + 1e-7) + math.ulp(lo)) / 2
            high_error = 1e-7 + transform_error + (math.ulp(hi - 1e-7) + math.ulp(hi)) / 2
            for suffix, value, error in (
                ('Min', lo, low_error), ('Max', hi, high_error),
                ('Length', length, low_error + high_error + math.ulp(length) / 2),
            ):
                quantities[f'{name}.{axis}{suffix}'] = ObservedQuantity(
                    value, 'mm', obj['type_id'], 'shape.bounds_mm', error)
    return quantities


def _parameter_args(identifier, parameter, value):
    if parameter is None or not parameter.editable:
        raise ParameterStateError(
            "parameter_not_editable",
            f"parameter is not editable: {identifier}",
        )
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
    ):
        raise ParameterStateError(
            "parameter_value_type_invalid",
            f"parameter value is invalid: {identifier}",
        )
    numeric = float(value)
    if parameter.property_type in {"App::PropertyInteger", "App::PropertyIntegerConstraint"} and (
        not numeric.is_integer() or not -(2**31) <= numeric < 2**31
    ):
        raise ParameterStateError(
            "parameter_value_type_invalid",
            f"integer parameter is not representable: {identifier}",
        )
    if parameter.minimum is not None and numeric < float(parameter.minimum):
        raise ParameterStateError(
            "parameter_value_out_of_range",
            f"parameter is below its committed minimum: {identifier}",
        )
    if parameter.maximum is not None and numeric > float(parameter.maximum):
        raise ParameterStateError(
            "parameter_value_out_of_range",
            f"parameter exceeds its committed maximum: {identifier}",
        )
    return {
        "object": parameter.object_name,
        "property": parameter.property_name,
        "value": int(numeric)
        if parameter.property_type in {"App::PropertyInteger", "App::PropertyIntegerConstraint"}
        else numeric,
        "expected_property_type": parameter.property_type,
        "unit": parameter.unit,
    }


def bind_parameter_writes(plan: FreeCADOperationPlan, state: dict) -> FreeCADOperationPlan:
    """Apply the same committed driver constraints to AI and explicit edits."""
    if state.get("schema_version") != "freecad-state.v2" or not any(op.action == "property.set" for op in plan.operations):
        return plan
    drivers = {p["id"]: p for p in state["parameters"]}
    operations = []
    for op in plan.operations:
        if op.action == "property.set":
            args = op.args
            identifier = f"{args['object']}.{args['property']}"
            if identifier in drivers:
                driver = FreeCADStateParameterV2.model_validate(drivers[identifier])
                if (args.get("unit") not in (None, driver.unit)
                        or args.get("expected_property_type") not in (None, driver.property_type)):
                    raise ValueError(f"{identifier} must use {driver.property_type} and unit {driver.unit}")
                value = args["value"]
                if isinstance(value, str):
                    value = float(value.strip().removesuffix(driver.unit or ""))
                op = op.model_copy(update={"args": _parameter_args(identifier, driver, value)})
        operations.append(op)
    return plan.model_copy(update={"operations": tuple(operations)})


def compile_parameter_operation_plan(
    state: dict[str, Any],
    modification: dict[str, Any],
    *,
    output_formats: tuple[str, ...],
) -> FreeCADOperationPlan:
    validated = FreeCADStateV2.model_validate(state)
    if modification.get('preserve') or modification.get('expected_linkage'):
        observed = observed_quantities(state)
        for key in [*modification.get('preserve', ()), *(u['parameter_id'] for u in modification.get('expected_linkage', ()))]:
            if key not in observed:
                raise ParameterStateError('measurement_unavailable', f'当前修订缺少量测依据：{key}')
    by_id = {parameter.id: parameter for parameter in validated.parameters}
    raw_updates = modification.get("parameter_updates")
    native_edits = modification.get('native_edits') or []
    if not isinstance(raw_updates, (list, tuple)) or (not raw_updates and not native_edits):
        raise ParameterStateError(
            "parameter_value_type_invalid",
            "parameter update batch must be non-empty",
        )
    identifiers = [
        str(item.get("parameter_id") or "")
        for item in raw_updates
        if isinstance(item, dict)
    ]
    if len(identifiers) != len(raw_updates):
        raise ParameterStateError(
            "parameter_value_type_invalid",
            "parameter update must be an object",
        )
    if len(identifiers) != len(set(identifiers)):
        raise ParameterStateError(
            "parameter_duplicate_update",
            "parameter update batch contains a duplicate ID",
        )
    operations: list[dict[str, Any]] = []
    for update in sorted(raw_updates, key=lambda item: str(item["parameter_id"])):
        identifier = str(update["parameter_id"])
        parameter = by_id.get(identifier)
        op_hash = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:16]
        operations.append({
            "op_id": f"set-parameter-{op_hash}",
            "action": "property.set",
            "args": _parameter_args(identifier, parameter, update.get("value")),
        })
    objects = {obj['name']:obj for obj in validated.objects}
    # A native Hole can silently reset its custom entrance dimensions when the
    # shaft temporarily reaches the old entrance diameter. Both final values
    # are already type/range/permission checked above. Order this proven pair
    # to avoid the setter side effect before the group's single recompute.
    for object_name, obj in objects.items():
        if obj['type_id'] != 'PartDesign::Hole':
            continue
        positions = {op['args']['property']: index for index, op in enumerate(operations)
                     if op['args']['object'] == object_name}
        if not {'Diameter', 'HoleCutDiameter'} <= positions.keys():
            continue
        shaft_index, mouth_index = positions['Diameter'], positions['HoleCutDiameter']
        shaft, mouth = operations[shaft_index], operations[mouth_index]
        if mouth['args']['value'] <= shaft['args']['value']:
            raise ParameterStateError('parameter_value_out_of_range',
                                      'hole entrance must remain wider than its shaft')
        old_mouth = next(p for p in validated.parameters
                         if p.object_name == object_name and p.property_name == 'HoleCutDiameter')
        if shaft['args']['value'] >= old_mouth.value:
            operations[shaft_index], operations[mouth_index] = mouth, shaft
    for index, edit in enumerate(native_edits):
        action, args = edit['action'], edit['args']
        if action in {'assembly.instance', 'assembly.place'}:
            validate_assembly_action(action, args, objects)
        elif action == 'sketch.set_constraint':
            sketch = objects.get(args['sketch'], {})
            constraints = sketch.get('inspection', {}).get('constraints', {}).get('items', [])
            constraint = next((c for c in constraints if c['index']==args['constraint_index']), None)
            if sketch.get('type_id') != 'Sketcher::SketchObject' or constraint is None:
                raise ParameterStateError('sketch_constraint_unavailable', '当前检查点没有此草图约束的完整记录')
            if constraint['type'] != args['expected_type'] or constraint.get('driving') is False:
                raise ParameterStateError('sketch_constraint_invalid', '约束类型已变化，或此约束仅用于测量')
            if constraint_expression_bindings(sketch, constraint):
                raise ParameterStateError('sketch_constraint_expression_protected', '该尺寸由原生关系驱动，请修改它的来源尺寸')
        elif action == 'sketch.patch_relations':
            from app.freecad.sketch_relations import relation_certificate
            try:
                relation_certificate(objects.get(args['sketch'],{}),args,list(objects.values()))
            except ValueError as exc:
                raise ParameterStateError('sketch_relation_protected',str(exc)) from exc
        else:
            raise ParameterStateError('native_edit_invalid', '此结构化操作尚未开放')
        operations.append({'op_id':f'native-edit-{index}', 'action':action, 'args':args})
    exports = tuple(dict.fromkeys(("fcstd", *output_formats)))
    operations.append({
        "op_id": "export-structured-parameters",
        "action": "document.export",
        "args": {"formats": list(exports), "basename": "model"},
    })
    return scope_plan_to_base(FreeCADOperationPlan(
        document_name="Model",
        operations=tuple(operations),
    ), state)
