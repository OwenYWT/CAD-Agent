"""Agent-selectable parameter trials. Authority and input identity stay server-side."""
from __future__ import annotations

from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from app.freecad.contracts import InstancePlacementArgs, ObjectName, SketchSetConstraintArgs
from app.freecad.inspection import constraint_expression_bindings
from app.freecad.selection import selected_targets
from app.freecad.state_contract import compile_parameter_operation_plan

PROBE_TOOL = "freecad_probe_parameters"
PROBE_KIND = "freecad-parameter-probe.v1"
RECEIPT_KIND = "freecad-probe-receipt.v1"


class ProbeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    parameter_id: str = Field(min_length=3, max_length=161)
    value: StrictInt | StrictFloat
    unit: Literal["mm", "deg"] | None


class ProbeCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    updates: tuple[ProbeUpdate | SketchSetConstraintArgs | InstancePlacementArgs, ...] = Field(
        min_length=1, max_length=8, description=(
            "Use parameter IDs, sketch.set_constraint arguments or assembly.place arguments for existing "
            "drivers. The compiler applies properties first, followed by native edits in order."))


class ParameterProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: tuple[ProbeCase, ...] = Field(min_length=1, max_length=4)
    objects: tuple[ObjectName, ...] = Field(min_length=1, max_length=4,
        description="Existing solid object names to measure. For two objects also reports minimum distance and intersection volume.")

    def compile(self, state: dict) -> list[list[dict]]:
        if not set(self.objects) <= {o["name"] for o in state["objects"]}:
            raise ValueError("Probe objects must be present in the current document")
        if len(set(self.objects)) != len(self.objects):
            raise ValueError("Duplicate probe objects")
        parameters = {p["id"]: p for p in state["parameters"]}
        batches = []
        for case in self.cases:
            properties, native = [], []
            targets = set()
            for update in case.updates:
                if not isinstance(update, ProbeUpdate):
                    if isinstance(update, SketchSetConstraintArgs):
                        action, target = "sketch.set_constraint", (update.sketch, update.constraint_index)
                    else:
                        action, target = "assembly.place", (update.object, "Placement")
                    if target in targets:
                        raise ValueError("Duplicate trial target")
                    targets.add(target)
                    native.append({"action": action, "args": update.model_dump(mode="json", exclude_none=True)})
                    continue
                parameter = parameters.get(update.parameter_id)
                if not parameter or parameter["unit"] != update.unit:
                    raise ValueError(f"Unknown parameter or unit mismatch for {update.parameter_id}")
                properties.append(update.model_dump())
            # This compiler also applies selection, type, bounds and expression ownership rules.
            plan = compile_parameter_operation_plan(state, {
                "parameter_updates": properties, "native_edits": native,
            }, output_formats=())
            batch = [op.args if op.action == "property.set" else {"action": op.action, "args": op.args}
                     for op in plan.operations[:-1]]
            if batch in batches:
                raise ValueError("Duplicate probe cases")
            batches.append(batch)
        return batches


class ProbeSource(BaseModel):
    """Only this envelope is persisted. It is never an executable operation plan."""
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["freecad-parameter-probe.v1"] = PROBE_KIND
    revision_id: UUID
    checkpoint_id: UUID | None
    fcstd_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    request: ParameterProbe


class _Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


_Vector = Annotated[list[float], Field(min_length=3, max_length=3)]


class _Bounds(_Observation):
    min: _Vector
    max: _Vector


class _Cylinder(_Observation):
    axis_point_mm: _Vector
    direction: _Vector
    radius_mm: float = Field(gt=0)


class _Measured(_Observation):
    object: ObjectName
    status: Literal["measured"]
    solid_count: int = Field(gt=0)
    volume_mm3: float = Field(gt=0)
    bounds_mm: _Bounds
    cylindrical_faces: list[_Cylinder] = Field(max_length=8)
    cylinders_truncated: bool


class _Unavailable(_Observation):
    object: ObjectName
    status: Literal["unavailable"]


class _ObservedCase(_Observation):
    index: int
    status: Literal["observed"]
    measurements: list[_Measured | _Unavailable] = Field(min_length=1, max_length=4)
    minimum_distance_mm: float | None = Field(default=None, ge=0)
    interference_volume_mm3: float | None = Field(default=None, ge=0)


class _FailedCase(_Observation):
    index: int
    status: Literal["failed"]
    parameter_id: str | None = None
    error_code: str = Field(max_length=160)
    message: str = Field(max_length=500)


class ProbeResult(_Observation):
    schema_version: Literal["freecad-probe-result.v1"]
    fcstd_sha256: str
    source_hash: str
    cases: list[_ObservedCase | _FailedCase] = Field(min_length=1, max_length=4)


def probe_targets(state: dict | None) -> tuple[dict[str, str | None], set[str]]:
    """Advertise only in-scope drivers. The compiler rechecks every submitted edit."""
    if not state or state.get("schema_version") != "freecad-state.v2":
        return {}, set()
    selection = state.get("selection_context") or {}
    if selection.get("topology_selector"):
        return {}, set()
    allowed = selected_targets(selection, {o["name"]: o for o in state["objects"]}) if selection else None
    units = {p["id"]: p["unit"] for p in state.get("parameters", ())
             if p.get("editable") and (allowed is None or p["object_name"] in allowed
                                       or p["id"] == selection.get("upstream_parameter_id"))}
    kinds = set()
    dimensions = get_args(SketchSetConstraintArgs.model_fields["expected_type"].annotation)
    for obj in state["objects"]:
        if allowed is not None and obj["name"] not in allowed:
            continue
        if obj.get("type_id") == "App::Link" and obj.get("instance"):
            kinds.add("assembly.place")
        if obj.get("type_id") == "Sketcher::SketchObject" and any(
                c.get("driving") and c.get("type") in dimensions and not constraint_expression_bindings(obj, c)
                for c in obj.get("inspection", {}).get("constraints", {}).get("items", [])):
            kinds.add("sketch.set_constraint")
    return units, kinds
