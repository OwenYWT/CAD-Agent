import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator, model_serializer
from pydantic.json_schema import SkipJsonSchema
from app.contracts.acceptance_v2 import VersionedAcceptance

from app.execution.contracts import ExecutionError
from app.parameters import CADParameter, extract_parameters
from app.config import settings
from app.domain.design_state import DesignChoices, DesignState
from app.domain.selection import SelectionContextV1
from app.domain.requirement_basis import RequirementBasisV1


_END_MILL = re.compile(
    r'最小(?:直径的)?(?:平底)?立铣刀(?:直径)?\s*(?:是|为|[:：=])?\s*[ØøΦφ]?\s*'
    r'(?P<diameter>\d+(?:\.\d+)?)\s*(?:mm|毫米)', re.I)


def end_mill_inputs(text):
    # Only an entire manufacturing clause can leave the part-dimension audit.
    items = []
    for clause in re.finditer(r'[^，,。；;\n!?！？]+', text):
        phrase = clause.group().strip().rstrip('.').rstrip()
        match = _END_MILL.fullmatch(phrase)
        if match:
            start = clause.start() + len(clause.group())-len(clause.group().lstrip())
            items.append((start, start+len(phrase), float(match['diameter'])))
    return items


PRINT_SETTING = re.compile(
    r'(?:^|(?<=[，,。；;\n!?！？]))\s*(喷嘴(?:直径)?|层高)\s*(?:是|为|[:：=])?\s*'
    r'(\d+(?:\.\d+)?)\s*(?:mm|毫米)\s*\.?(?=[，,。；;\n!?！？]|$)', re.I)


class ManufacturingProfile(BaseModel):
    process: Literal["fdm", "sla", "cnc", "laser_cut", "generic"] = "fdm"
    material: str = "PLA"
    nozzle_diameter_mm: float | None = 0.4
    layer_height_mm: float | None = 0.2
    build_volume_mm: list[float] = Field(default_factory=lambda: [220, 220, 250])

    min_end_mill_diameter_mm: float | None = Field(default=None, gt=0, le=1000, allow_inf_nan=False)

    @model_validator(mode="after")
    def milling_process(self):
        if self.min_end_mill_diameter_mm is not None and self.process != "cnc":
            raise ValueError("最小立铣刀直径仅适用于 CNC")
        return self

    @model_serializer(mode="wrap")
    def serialize_profile(self, handler):
        result = handler(self)
        if self.min_end_mill_diameter_mm is None:
            result.pop("min_end_mill_diameter_mm", None)
        return result

    @classmethod
    def generation_profile(cls, objective, supplied):
        sizes = {value for _, _, value in end_mill_inputs(objective)}
        clauses = re.split(r'[，,。；;\n]', objective)
        negation = re.compile(r'不(?:用|要|使用|采用|适合)|无需|禁止|避免|\b(?:without|avoid|not|no)\b', re.I | re.ASCII)
        positive = ','.join(negation.split(c, maxsplit=1)[0] for c in clauses)
        cnc = re.search(r'(?<![a-zA-Z0-9_])CNC(?![a-zA-Z0-9_])|数控铣削', positive, re.I)
        if supplied is not None and supplied.process != 'cnc':
            if sizes:
                raise ValueError('已指定最小立铣刀，请核对所选制造工艺')
            if supplied.process != 'fdm':
                return supplied
        if (supplied and supplied.process == 'fdm') or (supplied is None and not cnc and not sizes):
            settings = {}
            for match in PRINT_SETTING.finditer(objective):
                key = 'layer_height_mm' if match[1] == '层高' else 'nozzle_diameter_mm'
                value = float(match[2])
                if not 0 < value < float('inf') or settings.get(key, value) != value:
                    raise ValueError('请确认喷嘴直径和层高，每项需提供一个正数')
                settings[key] = value
            polymer = re.search(r'(?<![a-zA-Z0-9_])(?:PETG|PLA)(?![a-zA-Z0-9_])', positive, re.I)
            if not supplied and not settings and not polymer:
                return None
            if polymer:
                settings['material'] = polymer[0].upper()
            if supplied:
                settings.update(supplied.model_dump(exclude_unset=True))
            return cls.model_validate(settings)
        if supplied and supplied.min_end_mill_diameter_mm is not None:
            sizes.add(supplied.min_end_mill_diameter_mm)
        if len(sizes) > 1:
            raise ValueError('最小立铣刀直径有多个值，请确认使用的刀具')
        alloy = re.search(r'(?<![a-zA-Z0-9_.-])(?:6061|7075)(?:[ -]?T(?:6511|651|6|4))?(?![a-zA-Z0-9_-])', positive, re.I)
        material = re.sub(r'[ -]?(?=T)', '-', alloy[0].upper()) if alloy else '待确认'
        values = dict(process='cnc', material=material, nozzle_diameter_mm=None,
                      layer_height_mm=None, build_volume_mm=[])
        if supplied:
            values.update(supplied.model_dump(exclude_unset=True))
            if values['material'] == '待确认':
                values['material'] = material
        if sizes:
            values['min_end_mill_diameter_mm'] = sizes.pop()
        return cls.model_validate(values)

    @classmethod
    def fdm_pla_default(cls) -> "ManufacturingProfile":
        return cls(
            process="fdm",
            material="PLA",
            nozzle_diameter_mm=0.4,
            layer_height_mm=0.2,
            build_volume_mm=[220, 220, 250],
        )

    def label(self) -> str:
        if self.process == "fdm":
            return f"FDM {self.material}".strip()
        if self.process == "sla":
            return f"SLA {self.material}".strip()
        if self.process == "cnc":
            return f"CNC {self.material}".strip()
        if self.process == "laser_cut":
            return f"Laser cut {self.material}".strip()
        return self.material or "Generic"

    def prompt_context(self) -> str:
        fields = [f"process={self.process}", f"material={self.material}"]
        if self.nozzle_diameter_mm is not None:
            fields.append(f"nozzle={self.nozzle_diameter_mm}mm")
        if self.layer_height_mm is not None:
            fields.append(f"layer_height={self.layer_height_mm}mm")
        if self.min_end_mill_diameter_mm is not None:
            fields.append(f"minimum end mill diameter={self.min_end_mill_diameter_mm:g}mm")
        if self.build_volume_mm:
            fields.append("build_volume=" + "x".join(f"{value:g}" for value in self.build_volume_mm) + "mm")
        return "Manufacturing profile: " + ", ".join(fields)


class ParamConfig(BaseModel):
    value: float
    comment: str


class StepUpdate(BaseModel):
    step: str
    message: str
    status: str = "running"
    stage_id: str | None = None
    attempt: int | None = None
    started_at: str | None = None
    duration_ms: int | None = None
    detail: dict | None = None
    part_name: str | None = None
    part_index: int | None = None
    total_parts: int | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        allowed = {"queued", "running", "success", "warn", "failed", "skipped"}
        if value not in allowed:
            raise ValueError(f"status must be one of {sorted(allowed)}")
        return value

class BoundingBox(BaseModel):
    x_min: float
    x_max: float
    y_min: float
    y_max: float
    z_min: float
    z_max: float


class ValidationResult(BaseModel):
    is_watertight: bool = False
    bounding_box: BoundingBox | None = None
    volume: float = 0.0
    # 3D-printing feasibility (None = not evaluated)
    printable: bool | None = None
    fits_build_volume: bool | None = None
    min_wall_thickness: float | None = None
    print_warnings: list[str] = []


class AssemblyPartInfo(BaseModel):
    part_id: str | None = None
    name: str
    description: str = ""
    code: str  # individual part code (make_xxx function)
    code_hash: str | None = None
    status: str = "success"  # "success" | "failed"
    position: list[float] = [0, 0, 0]
    color: str = "lightgray"


class RecoveryAction(BaseModel):
    label: str
    prompt: str
    reason: str = ""
    action_type: Literal["retry_simpler", "fix_printability", "clarify", "explain", "inspect"]


class RepairStep(BaseModel):
    attempt: int
    stage: str  # "validation" | "static_analysis" | "execution" | "geometry" | "vision"
    error_type: str
    message: str
    action: str = "fix_error"
    status: str = "repaired"  # "repaired" | "failed" | "skipped"


class InspectCheck(BaseModel):
    """One deterministic geometry check in the inspect manifest (forgecad-style)."""
    name: str  # "watertight"|"build_volume"|"min_wall"|"dimension_range"|"volume"|"expected_dimensions"|"vision"|...
    status: str  # "pass" | "warn" | "fail"
    message: str
    source: str = "geometry"  # "geometry" | "dfm" | "step" | "vision"


class InspectReport(BaseModel):
    """Aggregated, deterministic evidence report for a produced model.

    Pure aggregation of already-computed facts (GeometryValidation + optional DFM) —
    no geometry is recomputed. `verdict` is the worst status across `checks`.
    success = "model produced"; this report = honest per-check evidence.
    """
    verdict: str = "pass"  # "pass" | "warn" | "fail" = worst check status
    printable: bool | None = None  # honest 3D-print verdict, copied from geometry
    is_watertight: bool = False
    bounding_box: BoundingBox | None = None
    volume: float = 0.0
    min_wall_thickness: float | None = None
    checks: list[InspectCheck] = Field(default_factory=list)
    print_warnings: list[str] = Field(default_factory=list)
    # optional DFM enrichment (only populated when DFM ran)
    design_score: int | None = None
    dfm_violations: list["RuleViolationModel"] = Field(default_factory=list)
    available_exports: list[str] = Field(default_factory=list)
    repair_attempts: int = 0
    source: str = "geometry_validator"


class CriticalDimension(BaseModel):
    name: str
    value: float | None = None
    unit: str = "mm"
    reason: str = ""


class DesignQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=1000)
    part_references: list[dict] = Field(default_factory=list, exclude=True)


class DesignBrief(BaseModel):
    # Server-owned inputs for drawings without a solid acceptance contract.
    design_state: SkipJsonSchema[DesignState | None] = None
    confirmed_inputs: SkipJsonSchema[list[str]] = Field(default_factory=list)
    intent_summary: str = ""
    artifact_type: str = "custom"
    manufacturing_posture: str = "printable"
    assumptions: list[str] = []
    critical_dimensions: list[CriticalDimension] = []
    functional_requirements: list[str] = []
    printability_targets: list[str] = []
    acceptance_criteria: list[str] = []
    open_questions: list[str] = []
    part_references: list[dict] = Field(default_factory=list)
    acceptance: VersionedAcceptance | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        result = handler(self)
        if self.design_state is None:
            result.pop('design_state', None)
        if not self.confirmed_inputs:
            result.pop("confirmed_inputs", None)
        if not self.part_references:
            result.pop('part_references', None)
        if self.acceptance is None:
            result.pop("acceptance", None)
        return result


class GenerationResult(BaseModel):
    success: bool
    needs_confirmation: bool = False
    manufacturing_profile: ManufacturingProfile | None = None
    request_id: str | None = None
    snapshot_id: str | None = None
    version: int | None = None
    project_id: UUID | None = None
    branch_id: UUID | None = None
    expected_base_revision_id: UUID | None = None
    revision_id: UUID | None = None
    workflow_run_id: UUID | None = None
    change_set_id: UUID | None = None
    task_status: str | None = None
    files: dict[str, str] = {}
    code: str | None = None
    params: dict[str, ParamConfig] | None = None
    parameters: list[CADParameter] | None = None
    execution_time_ms: int = 0
    attempts: int = 0
    repair_history: list[RepairStep] = Field(default_factory=list)
    recovery_actions: list[RecoveryAction] = Field(default_factory=list)
    error: dict | None = None
    validation: ValidationResult | None = None
    assembly_parts: list[AssemblyPartInfo] | None = None
    inspect_report: InspectReport | None = None
    plan: "CADPlan | None" = None  # the understood requirement brief (A2)
    design_brief: DesignBrief | None = None

    @model_validator(mode="after")
    def populate_parameters(self):
        if self.parameters is None and self.code:
            parsed = extract_parameters(self.code)
            self.parameters = parsed or None
        return self


class CADPlan(BaseModel):
    description: str
    part_type: str  # "box"|"bracket"|"cylinder"|"plate"|"flange"|"enclosure"|"custom"|"profile_2d"|"revolution"|"swept"|"organic"|"assembly"
    dimensions: dict[str, float]
    features: list[str]
    constraints: list[str] = []
    ambiguities: list[str] = []
    modeling_hint: str = ""  # "revolve"|"sweep"|"loft"|"extrude_cut"|"boolean_combine"|""
    design_brief: DesignBrief | None = None
    manufacturing_profile: ManufacturingProfile | None = None


class ModificationPlan(BaseModel):
    manufacturing_profile: SkipJsonSchema[ManufacturingProfile | None] = None
    design_state: SkipJsonSchema[DesignState | None] = None
    design_choices: SkipJsonSchema[DesignChoices | None] = None
    confirmed_inputs: SkipJsonSchema[list[str]] = Field(default_factory=list)
    description: str
    modification_type: str  # "dimension_change"|"add_feature"|"remove_feature"|"redesign"
    target_params: dict[str, float] = {}
    new_features: list[str] = []
    part_references: list[dict] = Field(default_factory=list)
    acceptance: VersionedAcceptance | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        result=handler(self)
        if self.design_state is None:
            result.pop('design_state', None)
        if self.design_choices is None or self.design_state is None:
            result.pop('design_choices', None)
        if self.manufacturing_profile is None:
            result.pop("manufacturing_profile", None)
        if not self.confirmed_inputs:
            result.pop("confirmed_inputs", None)
        if not self.part_references:
            result.pop('part_references', None)
        if self.acceptance is None:
            result.pop('acceptance',None)
        return result


# === REST API Request/Response Models (Scheme C) ===


_VALID_FORMATS = {"step", "stl", "dxf", "svg"}


def validate_output_formats(v: list[str]) -> list[str]:
    """Reject unknown output formats (was declared but never enforced)."""
    if not v:
        raise ValueError("output_formats cannot be empty")
    bad = [f for f in v if f not in _VALID_FORMATS]
    if bad:
        raise ValueError(
            f"Unsupported output_formats: {bad}. Allowed: {sorted(_VALID_FORMATS)}"
        )
    return v


class DurableRequestIdentity(BaseModel):
    """Optimistic-concurrency identity shared by every public write request.

    Every public MCAD write is durable. Accepting an incomplete identity would
    silently lose stale-base and idempotency guarantees, so validation fails
    before execution in every environment.
    """

    project_id: UUID
    branch_id: UUID
    expected_base_revision_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def require_durable_identity_after_cutover(cls, value):
        if not isinstance(value, dict):
            return value
        missing = [
            name
            for name in (
                "project_id",
                "branch_id",
                "expected_base_revision_id",
                "idempotency_key",
            )
            if value.get(name) is None
        ]
        if missing:
            raise ValueError(
                "durable MCAD writes require " + ", ".join(missing)
            )
        return value


DurablePrompt = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)
]


class GenerateRequest(DurableRequestIdentity):
    prompt: DurablePrompt
    requirement_basis: RequirementBasisV1 | None = None
    manufacturing_profile: ManufacturingProfile | None = None
    output_formats: list[str] = ["step", "stl"]

    _check_formats = field_validator("output_formats")(validate_output_formats)


class ModifyRequest(DurableRequestIdentity):
    code: str | None = Field(default=None, min_length=1, max_length=50000)
    modeling_backend: Literal["auto", "freecad", "cadquery"] = "auto"
    prompt: DurablePrompt
    requirement_basis: RequirementBasisV1 | None = None
    manufacturing_profile: ManufacturingProfile | None = None
    output_formats: list[str] = ["step", "stl"]
    expected_state_version: int | None = Field(default=None, ge=0, strict=True)
    selection_context: SelectionContextV1 | None = None

    _check_formats = field_validator("output_formats")(validate_output_formats)


class ExecuteRequest(DurableRequestIdentity):
    code: str = Field(..., min_length=1, max_length=50000)
    output_formats: list[str] = ["step", "stl"]

    _check_formats = field_validator("output_formats")(validate_output_formats)


class FeedbackRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=128)
    rating: str | None = Field(None, pattern="^(up|down)$")
    printed: str | None = Field(None, pattern="^(yes|no|not_yet)$")
    note: str | None = Field(None, max_length=2000)


class DurableAgentEventProjection(BaseModel):
    stage: str
    label: str
    status: str
    message: str
    step_key: str | None = None
    step_kind: str | None = None
    attempt_number: int | None = None
    gate: str | None = None
    mode: str | None = None
    outcome: str | None = None
    evidence_id: UUID | None = None
    evidence_hash: str | None = None
    risk_count: int | None = None


class DurableAgentValidationProjection(BaseModel):
    evidence_id: UUID
    evidence_hash: str
    gate: str
    mode: str
    outcome: str
    issues: list[str] = Field(default_factory=list)
    violations: list[dict[str, Any]] = Field(default_factory=list)


class DurableBOMProjection(BaseModel):
    status: Literal[
        "pending",
        "running",
        "succeeded",
        "not_applicable",
        "missing",
        "failed",
        "unsupported",
        "cancelled",
    ]
    revision_id: UUID | None = None
    evidence_id: UUID | None = None
    json_download_url: str | None = None
    csv_download_url: str | None = None
    error: ExecutionError | None = None


class DurableAgentSnapshotProjection(BaseModel):
    current_stage: str
    current_step_key: str | None = None
    current_step_kind: str | None = None
    current_status: str
    candidate_build_id: UUID | None = None
    candidate_status: str | None = None
    repair_count: int = 0
    plan: dict[str, Any] | None = None
    validations: list[DurableAgentValidationProjection] = Field(default_factory=list)
    risk_summary: dict[str, Any] | None = None
    bom: DurableBOMProjection | None = None


class DurableAffectedObject(BaseModel):
    object_id: str
    object_type: Literal["part", "assembly", "feature", "profile", "file"]
    label: str
    change: Literal["create", "modify", "remove", "inspect"]


class DurableConfirmationProjection(BaseModel):
    status: Literal["waiting"] = "waiting"
    workflow_run_id: UUID
    reason: str
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    affected_objects: list[DurableAffectedObject]
    selection_context: SelectionContextV1 | None = None


class DurableDesignQuestionProjection(BaseModel):
    status: Literal["waiting"] = "waiting"
    workflow_run_id: UUID
    reason: str
    question_id: str = Field(pattern=r'^[0-9a-f]{64}$')
    part_references: list[dict] = Field(default_factory=list)


class DurableTaskEvent(BaseModel):
    id: UUID
    workflow_run_id: UUID
    sequence: int
    event_type: str
    payload: dict[str, Any]
    projection: DurableAgentEventProjection | None = None
    occurred_at: datetime


class DurableTaskEventPage(BaseModel):
    workflow_run_id: UUID
    events: list[DurableTaskEvent]
    after_sequence: int
    next_cursor: int
    earliest_sequence: int
    current_sequence: int
    has_more: bool


class DurableAttemptSnapshot(BaseModel):
    id: UUID
    step_run_id: UUID
    attempt_number: int
    status: str
    worker_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    error: ExecutionError | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class DurableStepSnapshot(BaseModel):
    id: UUID
    step_key: str
    step_index: int
    kind: str
    status: str
    attempt_count: int
    error_code: str | None = None
    error_message: str | None = None
    error: ExecutionError | None = None
    attempts: list[DurableAttemptSnapshot] = Field(default_factory=list)


class DurableArtifactSnapshot(BaseModel):
    id: UUID
    revision_id: UUID
    artifact_kind: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    download_url: str
    created_at: datetime


class DurableChangeSetSummary(BaseModel):
    id: UUID
    status: str
    base_revision_id: UUID
    candidate_revision_id: UUID
    head_revision_id: UUID | None = None
    objective: str
    updated_at: datetime


class DurableTaskSnapshot(BaseModel):
    recovery_question: dict[str, Any] | None = None
    diagnostic_kind: Literal["constraint", "planning", "geometry"] | None = None
    id: UUID
    project_id: UUID
    requested_by_principal_id: UUID
    kind: str
    status: str
    request_payload: dict[str, Any]
    last_event_sequence: int
    cancellation_requested_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    error: ExecutionError | None = None
    created_at: datetime
    started_at: datetime | None = None
    updated_at: datetime
    completed_at: datetime | None = None
    steps: list[DurableStepSnapshot] = Field(default_factory=list)
    artifacts: list[DurableArtifactSnapshot] = Field(default_factory=list)
    change_set: DurableChangeSetSummary | None = None
    agent: DurableAgentSnapshotProjection | None = None
    confirmation: DurableConfirmationProjection | DurableDesignQuestionProjection | None = None
    parameters: list[CADParameter] = Field(default_factory=list)
    parameter_state_sha256: str | None = None


class TaskConfirmationRequest(BaseModel):
    accepted: bool
    note: str = Field(default="", max_length=4000)
    question_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    plan_hash: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class TaskCancellationRequest(BaseModel):
    reason: str = Field(default="用户取消", min_length=1, max_length=4000)


class ChangeSetReviewRequest(BaseModel):
    note: str = Field(default="", max_length=4000)


class ChangeSetRequiredNoteRequest(BaseModel):
    note: str = Field(min_length=1, max_length=4000)


class ChangeSetActionResponse(BaseModel):
    change_set_id: UUID
    status: str
    replayed: bool


class GenerateResponse(BaseModel):
    request_id: str
    success: bool
    needs_confirmation: bool = False
    manufacturing_profile: ManufacturingProfile | None = None
    snapshot_id: str | None = None
    version: int | None = None
    project_id: UUID | None = None
    branch_id: UUID | None = None
    expected_base_revision_id: UUID | None = None
    revision_id: UUID | None = None
    workflow_run_id: UUID | None = None
    change_set_id: UUID | None = None
    task_status: str | None = None
    files: dict[str, str] = {}
    code: str | None = None
    params: dict[str, ParamConfig] | None = None
    parameters: list[CADParameter] | None = None
    parameter_state_sha256: str | None = None
    execution_time_ms: int = 0
    attempts: int = 0
    repair_history: list[RepairStep] = Field(default_factory=list)
    recovery_actions: list[RecoveryAction] = Field(default_factory=list)
    error: dict | None = None
    validation: ValidationResult | None = None
    assembly_parts: list[AssemblyPartInfo] | None = None
    inspect_report: InspectReport | None = None
    plan: "CADPlan | None" = None  # the understood requirement brief (A2)
    design_brief: DesignBrief | None = None
    dfm_analysis: dict | None = None  # deprecated alias; kept for the analyze-endpoint contract

    @model_validator(mode="after")
    def populate_parameters(self):
        if self.parameters is None and self.code:
            parsed = extract_parameters(self.code)
            self.parameters = parsed or None
        return self


# === Design Analysis / DFM ===


class AnalyzeRequest(BaseModel):
    asynchronous: bool = False
    source_revision_id: str | None = None
    idempotency_key: str | None = Field(None, min_length=1, max_length=200)
    code: str = Field("", max_length=50000)
    description: str = Field("", max_length=5000)
    process: str | None = None  # filter rules by process; None = evaluate all
    material: str | None = None  # material hint for knowledge graph constraint lookup


class DFMIssueModel(BaseModel):
    category: str
    severity: str  # "critical" | "warning" | "info"
    description: str
    suggestion: str
    location: str = ""


class RuleViolationModel(BaseModel):
    rule_id: str
    process: str
    category: str
    severity: str
    source: str  # "geometric" | "heuristic"
    actual_value: float | None = None
    message: str = ""
    suggestion: str = ""


class Annotation3D(BaseModel):
    """A 3D annotation marking a DFM issue on the model."""
    id: str
    type: str  # "point_marker" | "face_highlight" | "dimension"
    severity: str  # "critical" | "warning" | "info"
    position: list[float]  # [x, y, z] world coordinates
    normal: list[float] | None = None
    label: str  # short label e.g. "壁厚 0.6mm"
    detail: str = ""  # full description
    category: str = ""  # DFM issue category
    face_ids: list[int] | None = None  # STEP face IDs for highlighting


class StepAnalysisSummary(BaseModel):
    """Summary of STEP-based precise analysis (for frontend display)."""
    available: bool = False
    face_count: int = 0
    edge_count: int = 0
    feature_count: int = 0
    min_wall_thickness: float | None = None
    min_fillet_radius: float | None = None
    min_hole_diameter: float | None = None
    min_draft_angle: float | None = None
    features: list[dict] = []  # simplified feature list for display


class DesignAnalysisResponse(BaseModel):
    design_score: int | None = None
    evaluation_status: str = "indeterminate"
    evaluated_rules: list[dict] = []
    analysis_errors: list[str] = []
    rule_configuration: dict | None = None
    source_revision_id: str | None = None
    process: str | None = None
    material: str | None = None
    design_summary: str = ""
    structural_issues: list[str] = []
    functional_notes: list[str] = []
    recommended_process: str = ""
    process_compatibility: dict[str, str] = {}
    dfm_issues: list[DFMIssueModel] = []
    estimated_difficulty: str = "medium"
    geometry: dict = {}
    rule_violations: list[RuleViolationModel] = []
    step_analysis: StepAnalysisSummary = StepAnalysisSummary()
    annotations: list[Annotation3D] = []


# Resolve forward references: InspectReport -> RuleViolationModel, and the two response
# models -> CADPlan (defined between them). All target types now exist.
InspectReport.model_rebuild()
GenerationResult.model_rebuild()
GenerateResponse.model_rebuild()
