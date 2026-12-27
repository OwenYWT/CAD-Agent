"""Versioned, execution-free plan contract for the durable Agent workflow."""
from __future__ import annotations

from enum import Enum
import math
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer

from app.contracts.geometry_request import is_whole_world_scope
from app.models.schemas import DesignBrief
from app.domain.selection import SelectionContextV1


Identifier = str
OutputFormat = Literal["fcstd", "step", "stl", "dxf", "svg", "png", "json"]


class FrozenContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ConfirmationPolicy(str, Enum):
    NONE = "none"
    REQUIRED = "required"


class GateMode(str, Enum):
    REQUIRED = "required"
    ADVISORY = "advisory"
    DISABLED = "disabled"


def resolve_solid_count_policy(plan: dict) -> dict:
    """Freeze one step-local count policy; imported counts are applied at runtime."""
    criteria = ((plan.get('design_brief') or {}).get('acceptance') or {}).get('checks', [])
    checks = [c for c in criteria
              if c['kind'] == 'solid_count' and c.get('required', True)
              and is_whole_world_scope(c.get('scope') or {})]
    # The source-bound body/lid relationship includes two separate material
    # components. It must survive a provider's generic "simple part" label.
    # This is resolved before freezing, never by rewriting a saved policy.
    if any(c['kind'] == 'assembly_predicate' and c.get('required', True)
           and c.get('scope', {}).get('assembly_measurement') == 'body_lid_fit'
           for c in criteria):
        checks = [*checks, {'comparison': {'op': 'eq', 'value': 2}}]
    lower, upper = 0, math.inf
    for check in checks:
        comparison = check.get('comparison') or {'op': 'eq', 'value': check['nominal']}
        op = comparison['op']
        if op == 'eq':
            lower, upper = max(lower, comparison['value']), min(upper, comparison['value'])
        elif op in {'ge', 'range'}:
            lower = max(lower, comparison['lower'])
        if op in {'le', 'range'}:
            upper = min(upper, comparison['upper'])
    if lower > upper:
        raise ValueError('explicit solid count requirements conflict')
    expected = int(lower) if lower == upper else None
    steps = {}
    for step in plan['steps']:
        if step['kind'] == 'assembly_part':
            value, source = 1, 'component_policy'
        elif checks:
            value, source = expected, 'frozen_acceptance'
        elif (plan['operation'] == 'generate' and plan['model_kind'] not in {'profile_2d', 'assembly'}
              and not any(c['kind'] == 'solid_count' and c.get('required', True) for c in criteria)
              and not (plan.get('design_brief') or {}).get('design_state')):
            value, source = 1, 'single_part_policy'
        else:
            value, source = None, 'independent_geometry'
        steps[step['step_key']] = {'expected_solid_count': value, 'source': source}
    return {'schema_version': 'solid-count-policy.v1', 'steps': steps}


class ValidationGatePolicy(FrozenContract):
    mode: GateMode
    repair_budget: int = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def disabled_gate_has_no_repairs(self) -> "ValidationGatePolicy":
        if self.mode is GateMode.DISABLED and self.repair_budget:
            raise ValueError("disabled validation gate cannot have a repair budget")
        return self


class AgentValidationPolicy(FrozenContract):
    artifact_integrity: ValidationGatePolicy = Field(
        default_factory=lambda: ValidationGatePolicy(
            mode=GateMode.REQUIRED,
            repair_budget=0,
        )
    )
    geometry: ValidationGatePolicy = Field(
        default_factory=lambda: ValidationGatePolicy(
            mode=GateMode.REQUIRED,
            repair_budget=2,
        )
    )
    visual: ValidationGatePolicy = Field(
        default_factory=lambda: ValidationGatePolicy(
            mode=GateMode.ADVISORY,
            repair_budget=1,
        )
    )
    dfm: ValidationGatePolicy = Field(
        default_factory=lambda: ValidationGatePolicy(
            mode=GateMode.ADVISORY,
            repair_budget=0,
        )
    )
    bom: ValidationGatePolicy = Field(
        default_factory=lambda: ValidationGatePolicy(
            mode=GateMode.DISABLED,
            repair_budget=0,
        )
    )

    @model_validator(mode="after")
    def integrity_is_always_required(self) -> "AgentValidationPolicy":
        if self.artifact_integrity.mode is not GateMode.REQUIRED:
            raise ValueError("artifact integrity must be a required gate")
        return self


class AffectedObject(FrozenContract):
    object_id: Identifier = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
    )
    object_type: Literal["part", "assembly", "feature", "profile", "file"]
    label: str = Field(min_length=1, max_length=240)
    change: Literal["create", "modify", "remove", "inspect"]


class AgentPlanStep(FrozenContract):
    step_key: Identifier = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
    )
    kind: Literal[
        "model",
        "assembly_part",
        "assembly_combine",
        "modify",
        "export",
    ]
    description: str = Field(min_length=1, max_length=4000)
    depends_on: tuple[Identifier, ...] = ()
    affected_object_ids: tuple[Identifier, ...] = ()
    output_formats: tuple[OutputFormat, ...] = ()
    part_name: str | None = Field(default=None, max_length=120)
    part_dimensions: dict[str, float] = Field(default_factory=dict)
    part_position: tuple[float, float, float] | None = Field(
        default=None,
        description=(
            "Target position in millimetres for the centre of the part's "
            "axis-aligned bottom bounding-box face (x/y centre, z minimum)."
        ),
    )
    part_color: Literal[
        "lightgray", "steelblue", "orange", "green", "red", "gold", "silver"
    ] | None = None

    @model_validator(mode="after")
    def references_are_unique(self) -> "AgentPlanStep":
        for label, values in (
            ("depends_on", self.depends_on),
            ("affected_object_ids", self.affected_object_ids),
            ("output_formats", self.output_formats),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"{label} cannot contain duplicates")
        if self.step_key in self.depends_on:
            raise ValueError("step cannot depend on itself")
        if self.kind == "assembly_part" and not (self.part_name or "").strip():
            raise ValueError("assembly part step requires part_name")
        if self.kind == "assembly_part" and (
            self.part_position is None or self.part_color is None
        ):
            raise ValueError("assembly part step requires position and color")
        if any(
            not math.isfinite(value) or value <= 0
            for value in self.part_dimensions.values()
        ):
            raise ValueError("assembly part dimensions must be finite and positive")
        if self.part_position is not None and any(
            not math.isfinite(value) for value in self.part_position
        ):
            raise ValueError("assembly part position must contain finite values")
        if self.kind != "assembly_part" and any(
            (
                self.part_name is not None,
                bool(self.part_dimensions),
                self.part_position is not None,
                self.part_color is not None,
            )
        ):
            raise ValueError("part metadata is only valid for assembly part steps")
        return self


class AgentPlan(FrozenContract):
    schema_version: Literal["durable-agent-plan.v1"] = (
        "durable-agent-plan.v1"
    )
    objective: str = Field(min_length=1, max_length=4000)
    operation: Literal["generate", "modify"]
    model_kind: Literal["simple", "complex", "assembly", "profile_2d"]
    modeling_strategy: str = Field(min_length=1, max_length=120)
    modeling_backend: Literal["freecad", "cadquery"] | None = None
    design_brief: DesignBrief
    expected_base_revision_id: UUID | None = None
    selection_context: SelectionContextV1 | None = None
    affected_objects: tuple[AffectedObject, ...]
    steps: tuple[AgentPlanStep, ...]
    confirmation_policy: ConfirmationPolicy = ConfirmationPolicy.NONE
    confirmation_reason: str | None = Field(default=None, max_length=1000)
    validation_policy: AgentValidationPolicy = Field(
        default_factory=AgentValidationPolicy
    )

    @model_validator(mode="after")
    def validate_graph_and_policy(self) -> "AgentPlan":
        if not self.affected_objects:
            raise ValueError("Agent plan requires at least one affected object")
        if not self.steps:
            raise ValueError("Agent plan requires at least one modeling step")

        object_ids = [item.object_id for item in self.affected_objects]
        if len(object_ids) != len(set(object_ids)):
            raise ValueError("affected object IDs must be unique")

        seen_steps: set[str] = set()
        known_objects = set(object_ids)
        for step in self.steps:
            if step.step_key in seen_steps:
                raise ValueError("step keys must be unique")
            missing_dependencies = set(step.depends_on) - seen_steps
            if missing_dependencies:
                raise ValueError(
                    "step dependency must reference an earlier step: "
                    + ", ".join(sorted(missing_dependencies))
                )
            unknown_objects = set(step.affected_object_ids) - known_objects
            if unknown_objects:
                raise ValueError(
                    "step references unknown affected object: "
                    + ", ".join(sorted(unknown_objects))
                )
            seen_steps.add(step.step_key)

        if (
            self.operation == "modify"
            and self.confirmation_policy is not ConfirmationPolicy.REQUIRED
        ):
            raise ValueError("modification plan requires confirmation")
        if self.operation == "modify" and self.expected_base_revision_id is None:
            raise ValueError("modification plan requires expected base revision")
        if (
            self.confirmation_policy is ConfirmationPolicy.REQUIRED
            and not (self.confirmation_reason or "").strip()
        ):
            object.__setattr__(
                self,
                "confirmation_reason",
                "计划会修改或创建工程对象，请确认后执行。",
            )
        return self

    @model_serializer(mode="wrap")
    def preserve_unselected_plan_hash(self, handler):
        payload = handler(self)
        if self.selection_context is None:
            payload.pop("selection_context", None)
        return payload

    def temporal_payload(self) -> dict:
        """Return the complete deterministic payload stored in Temporal history."""
        return self.model_dump(mode="json", exclude_none=False)


def enforce_design_validation(plan: AgentPlan, *, autonomous: bool, acceptance_enabled: bool = True) -> AgentPlan:
    """Enable visual checks and repairs without overstating image certainty.

    Confirmed visual contradictions always block in the workflow, even for an
    advisory gate. Inconclusive advisory images require explicit risk review;
    an explicitly required visual gate still blocks inconclusive results.
    Exact user edits and history restores never authorize autonomous redesign.
    Their existing checks remain visible, with all repair budgets disabled.
    """
    payload = plan.temporal_payload()
    policies = payload["validation_policy"]
    if not acceptance_enabled:
        brief = plan.design_brief
        if not autonomous or not brief.design_state or brief.acceptance is not None:
            raise ValueError("Only a design-only chat plan can omit independent acceptance")
        # The mandatory geometry gate still checks the exported files in the CAD kernel.
        # BOM consistency of multi-file assemblies also remains a delivery invariant.
        for gate in ("visual", "dfm"):
            policies[gate] = {"mode": "disabled", "repair_budget": 0}
        payload["design_brief"]["acceptance_criteria"] = []
    elif autonomous and plan.model_kind != "profile_2d":
        if policies["visual"]["mode"] == "disabled":
            policies["visual"]["mode"] = "advisory"
        contract = plan.design_brief.acceptance
        if plan.design_brief.design_state and contract and not contract.verification_limits:
            # A missing final audit must not approve a measured but semantically incomplete part.
            policies["visual"]["mode"] = "required"
        sourced = contract is not None and contract.schema_version == "engineering-acceptance.v2"
        for gate in ("visual", "dfm"):
            policy = policies[gate]
            if sourced and (policy["mode"] == "advisory" or plan.design_brief.design_state):
                # Advice alone cannot authorize a rewrite. A visible
                # contradiction still blocks approval under the gate policy.
                policy["repair_budget"] = 0
            elif policy["mode"] != "disabled":
                policy["repair_budget"] = max(1, policy["repair_budget"])
    elif not autonomous:
        for policy in policies.values():
            policy["repair_budget"] = 0
    return AgentPlan.model_validate(payload)


def normalize_agent_plan_backend(
    *,
    operation: Literal["generate", "modify"],
    request_modeling_backend: Literal["auto", "freecad", "cadquery"],
    plan_candidate: AgentPlan,
) -> AgentPlan:
    """Return the only plan copy allowed to be hashed or persisted."""
    if operation != plan_candidate.operation:
        raise ValueError("agent_plan_operation_mismatch")
    if operation == "generate":
        backend: Literal["freecad", "cadquery"] = (
            "cadquery"
            if plan_candidate.model_kind == "profile_2d" or (plan_candidate.model_kind == "assembly"
                and plan_candidate.modeling_strategy != "freecad_operations")
            else "freecad"
        )
        return plan_candidate.model_copy(update={"modeling_backend": backend})
    if request_modeling_backend not in {"freecad", "cadquery"}:
        raise ValueError("agent_modify_backend_unresolved")
    if (
        plan_candidate.modeling_backend is not None
        and plan_candidate.modeling_backend != request_modeling_backend
    ):
        raise ValueError("agent_plan_backend_mismatch")
    return plan_candidate.model_copy(
        update={"modeling_backend": request_modeling_backend}
    )
