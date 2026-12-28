export interface ParamConfig {
  value: number;
  comment: string;
}

export interface ManufacturingProfile {
  process: "fdm" | "sla" | "cnc" | "laser_cut" | "generic";
  material: string;
  nozzle_diameter_mm?: number | null;
  layer_height_mm?: number | null;
  build_volume_mm: number[];
  min_end_mill_diameter_mm?: number;
}


export interface CADParameter {
  name: string;
  display_name: string;
  value: number;
  default_value: number;
  type: "number";
  min?: number | null;
  max?: number | null;
  step?: number | null;
  unit?: string | null;
  group?: string | null;
  comment?: string | null;
  line?: number | null;
  source?: "code" | "freecad";
  object_name?: string | null;
  property_name?: string | null;
  property_type?: string | null;
}

export type StepStatus = "queued" | "running" | "success" | "warn" | "failed" | "skipped";

export interface StepUpdate {
  /** From the durable projection only, never an event name or machine payload. */
  projectionMessage?: string;
  replayed?: boolean;
  step: string;
  message: string;
  status?: StepStatus;
  stage_id?: string | null;
  attempt?: number | null;
  started_at?: string | null;
  duration_ms?: number | null;
  detail?: Record<string, unknown> | null;
  part_name?: string;
  part_index?: number;
  total_parts?: number;
}

export interface RunCreatedEvent {
  run_id: string;
  session_id: string;
  panel_id?: string;
  status: "pending" | "running" | "succeeded" | "failed" | "blocked" | "cancelled" | string;
  capability?: string | null;
  user_prompt?: string | null;
  created_at?: string | null;
}

export interface AgentStepEvent {
  run_id?: string | null;
  panel_id?: string;
  step_type: string;
  status: StepStatus | "succeeded" | "pending" | "blocked" | "cancelled" | string;
  message: string;
  started_at?: string | null;
  duration_ms?: number | null;
  detail?: Record<string, unknown> | null;
  legacy_step?: StepUpdate;
}

export interface ArtifactUpdateEvent {
  request_id?: string | null;
  panel_id?: string;
  artifact_type: string;
  path: string;
}

export interface BoundingBox {
  x_min: number;
  x_max: number;
  y_min: number;
  y_max: number;
  z_min: number;
  z_max: number;
}

export interface ValidationData {
  acceptance_status?: "not_requested";
  // Legacy mesh measurements are absent in durable gate-only summaries.
  is_watertight?: boolean;
  bounding_box?: BoundingBox | null;
  volume?: number;
  status?: string;
  issue_count?: number;
  gates?: Array<{
    gate: string;
    mode: string;
    outcome: string;
    evidence_id?: string;
    evidence_hash?: string;
    issues?: string[];
  }>;
  printable?: boolean | null;
  fits_build_volume?: boolean | null;
  min_wall_thickness?: number | null;
  print_warnings?: string[];
}

export interface AssemblyPartInfo {
  part_id?: string | null;
  name: string;
  description: string;
  code: string;
  code_hash?: string | null;
  status: "success" | "failed";
  position: number[];
  color: string;
}


export interface RecoveryAction {
  label: string;
  prompt: string;
  reason: string;
  action_type: "retry_simpler" | "fix_printability" | "clarify" | "explain" | "inspect";
}

export interface RepairStep {
  attempt: number;
  stage: "validation" | "static_analysis" | "execution" | "geometry" | "vision" | string;
  error_type: string;
  message: string;
  action: string;
  status: "repaired" | "failed" | "skipped" | string;
}

export interface InspectCheck {
  name: string;
  status: "pass" | "warn" | "fail";
  message: string;
  source: "geometry" | "dfm" | "step" | "vision";
}

export interface InspectReport {
  verdict: "pass" | "warn" | "fail";
  printable?: boolean | null;
  is_watertight: boolean;
  bounding_box: BoundingBox | null;
  volume: number;
  min_wall_thickness?: number | null;
  checks: InspectCheck[];
  print_warnings: string[];
  design_score?: number | null;
  dfm_violations?: RuleViolation[];
  available_exports?: string[];
  repair_attempts?: number;
  source?: string;
}

export interface CriticalDimension {
  name: string;
  value?: number | null;
  unit: string;
  reason: string;
}

interface DesignRequirement {
  id: string;
  condition: string;
  part_id: string;
  feature_id: string;
  source_id: string;
  quote: string;
}

export interface DesignBrief {
  design_state?: {
    schema_version: "design-state.v1";
    active: DesignRequirement[];
    retired: DesignRequirement[];
    obligations: Record<string, { evidence: string; condition: string }>;
  };
  intent_summary: string;
  artifact_type: string;
  manufacturing_posture: string;
  assumptions: string[];
  critical_dimensions: CriticalDimension[];
  functional_requirements: string[];
  printability_targets: string[];
  acceptance_criteria: string[];
  open_questions: string[];
  part_references?: Array<{
    designation: string; source?: string; manufacturer?: string; drawing?: string; datasheet?: string; model_download_page?: string;
    mount_face_max_mm?: number[]; mount_pitch_mm?: number[]; mount_threads?: string;
  }>;
}

export interface CADPlanBrief {
  description: string;
  part_type: string;
  dimensions: Record<string, number>;
  features: string[];
  constraints?: string[];
  ambiguities?: string[];
  modeling_hint?: string;
  design_brief?: DesignBrief | null;
  manufacturing_profile?: ManufacturingProfile | null;
}

export interface GenerationResult {
  task_artifacts?: DurableTaskSnapshot["artifacts"];
  submission_id?: string;
  submission_outcome?: "rejected" | "unknown";
  request_id?: string;
  task_id?: string;
  needs_confirmation?: boolean;
  manufacturing_profile?: ManufacturingProfile | null;
  snapshot_id?: string;
  project_id?: string;
  branch_id?: string;
  expected_base_revision_id?: string;
  revision_id?: string;
  workflow_run_id?: string;
  change_set_id?: string;
  task_status?: string;
  version?: number;
  success: boolean;
  files?: Record<string, string>;
  code?: string;
  params?: Record<string, ParamConfig>;
  parameters?: CADParameter[] | null;
  parameter_state_sha256?: string | null;
  execution_time_ms?: number;
  attempts?: number;
  repair_history?: RepairStep[];
  recovery_actions?: RecoveryAction[];
  error?: {
    type: string;
    message: string;
    details?: Record<string, unknown>;
    retryable?: boolean;
  };
  validation?: ValidationData;
  assembly_parts?: AssemblyPartInfo[];
  inspect_report?: InspectReport | null;
  plan?: CADPlanBrief | null;
  design_brief?: DesignBrief | null;
}

export interface ModelSnapshotSummary {
  id: string;
  project_id?: string;
  branch_id?: string;
  revision_id?: string;
  panel_id: string;
  parent_snapshot_id?: string | null;
  version: number;
  source: "generation" | "execute_code" | "parameter_edit" | "modify_part" | string;
  prompt: string;
  status: "pass" | "warn" | "fail" | "unknown";
  validation?: ValidationData | null;
  created_at: string;
  inspect_verdict?: "pass" | "warn" | "fail" | null;
  available_exports?: string[];
}

export interface ModelSnapshotDetail extends ModelSnapshotSummary {
  code: string;
  result: GenerationResult;
  files?: Record<string, string>;
  params?: Record<string, ParamConfig> | null;
  parameters?: CADParameter[] | null;
  inspect_report?: InspectReport | null;
  repair_history?: RepairStep[];
}

export interface SnapshotChangeList {
  added: string[];
  removed: string[];
  changed: string[];
  unchanged: string[];
}

export interface ModelSnapshotDiff {
  from_snapshot_id: string;
  to_snapshot_id: string;
  model_changes?: {
    code_changed?: boolean;
    prompt_changed?: boolean;
    source_changed?: boolean;
    inspect_verdict?: { from?: string | null; to?: string | null };
    bounding_box?: { from?: unknown; to?: unknown };
    volume?: { from?: unknown; to?: unknown };
  };
  file_changes?: SnapshotChangeList;
  parameter_changes?: SnapshotChangeList;
  part_changes?: SnapshotChangeList;
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  result?: GenerationResult;
}

export interface MultiStepInfo {
  phase: string;
  description: string;
  status: "pending" | "running" | "done" | "error";
}

export interface DFMIssue {
  category: string;
  severity: "critical" | "warning" | "info";
  description: string;
  suggestion: string;
  location: string;
}

export interface RuleViolation {
  rule_id: string;
  process: string;
  category: string;
  severity: string;
  source: "geometric" | "heuristic";
  actual_value: number | null;
  message: string;
  suggestion: string;
}

export type { DFMRuleData } from "./dfm";

export interface StepAnalysisSummary {
  available: boolean;
  face_count: number;
  edge_count: number;
  feature_count: number;
  min_wall_thickness: number | null;
  min_fillet_radius: number | null;
  min_hole_diameter: number | null;
  min_draft_angle: number | null;
  features: { type: string; dimensions: Record<string, unknown>; center: number[] }[];
}

export interface DesignAnalysis {
  design_score: number | null;
  evaluation_status?: "passed" | "warning" | "failed" | "indeterminate";
  evaluated_rules?: { rule_id: string; status: string; reason?: string; unit?: string; threshold_min?: number | null; threshold_max?: number | null; actual_value?: number | null }[];
  rule_configuration?: { schema_version: string; sha256: string; tenant_id: string; principal_id: string; process: string | null; origin: string; rules: { id: string; enabled: boolean; unit: string; threshold_min: number | null; threshold_max: number | null }[] } | null;
  analysis_errors?: string[];
  source_revision_id?: string | null;
  process?: string | null;
  material?: string | null;
  design_summary: string;
  structural_issues: string[];
  functional_notes: string[];
  recommended_process: string;
  process_compatibility: Record<string, string>;
  dfm_issues: DFMIssue[];
  estimated_difficulty: string;
  geometry: Record<string, unknown>;
  rule_violations: RuleViolation[];
  step_analysis?: StepAnalysisSummary;
  annotations?: Annotation3D[];
}

export interface Annotation3D {
  id: string;
  type: "point_marker" | "face_highlight" | "dimension";
  severity: "critical" | "warning" | "info";
  position: [number, number, number];
  normal?: [number, number, number] | null;
  label: string;
  detail: string;
  category: string;
  face_ids?: number[] | null;
}

export interface DurableTaskSubmittedEvent {
  submission_id?: string;
  workflow_run_id: string;
  retry_of_workflow_run_id?: string;
  project_id: string;
  branch_id: string;
  expected_base_revision_id: string;
  panel_id: string;
  status: string;
}

export type WSMessage =
  | { type: "submission_not_found"; data: { panel_id: string; submission_id: string } }
  | { type: "step_update"; data: StepUpdate & { panel_id?: string } }
  | { type: "run_created"; data: RunCreatedEvent }
  | { type: "agent_step"; data: AgentStepEvent }
  | { type: "artifact_update"; data: ArtifactUpdateEvent }
  | {
      type: "task_submitted";
      data: DurableTaskSubmittedEvent;
    }
  | { type: "diagnostics"; data: { panel_id?: string; message: string; detail?: Record<string, unknown> | null } }
  | { type: "generation_result"; data: GenerationResult & { panel_id?: string } }
  | {
      type: "task_status";
      data: {
        task_id?: string | null;
        panel_id?: string;
        status: string;
      };
    }
  | { type: "assistant_message"; data: { content: string } };

export interface DurableTaskEvent {
  id: string;
  workflow_run_id: string;
  sequence: number;
  event_type: string;
  payload: Record<string, unknown>;
  projection?: DurableAgentEventProjection | null;
  occurred_at: string;
}

export interface DurableAgentEventProjection {
  stage: string;
  label: string;
  status: StepStatus;
  message: string;
  step_key?: string | null;
  step_kind?: string | null;
  attempt_number?: number | null;
  gate?: string | null;
  mode?: string | null;
  outcome?: string | null;
  evidence_id?: string | null;
  evidence_hash?: string | null;
  risk_count?: number | null;
}

export interface DurableAgentValidationProjection {
  evidence_id: string;
  evidence_hash: string;
  gate: string;
  mode: string;
  outcome: string;
  issues: string[];
  violations: Record<string, unknown>[];
}

export interface DurableAgentSnapshotProjection {
  current_stage: string;
  current_step_key?: string | null;
  current_step_kind?: string | null;
  current_status: string;
  candidate_build_id?: string | null;
  candidate_status?: string | null;
  repair_count: number;
  plan?: Record<string, unknown> | null;
  validations: DurableAgentValidationProjection[];
  risk_summary?: Record<string, unknown> | null;
  bom?: DurableBOMProjection | null;
}

export interface DurableBOMProjection {
  status: "pending" | "running" | "succeeded" | "not_applicable"
    | "missing" | "failed" | "unsupported" | "cancelled";
  revision_id?: string | null;
  evidence_id?: string | null;
  json_download_url?: string | null;
  csv_download_url?: string | null;
  error?: StructuredExecutionError | null;
}

export interface FreeCADBOMRow {
  index: string;
  name: string;
  quantity: number;
  file_name: string;
  properties: Record<string, string>;
}

export interface FreeCADBOMDocument {
  schema_version: "freecad-bom.v1";
  source: Record<string, unknown>;
  generator: Record<string, unknown>;
  columns: string[];
  rows: FreeCADBOMRow[];
}

export interface DurableAffectedObject {
  object_id: string;
  object_type: "part" | "assembly" | "feature" | "profile" | "file";
  label: string;
  change: "create" | "modify" | "remove" | "inspect";
}

export type DurableConfirmationProjection = {
  status: "waiting";
  workflow_run_id: string;
  reason: string;
  selection_context?: import("./selection").SelectionContext | null;
} & (
  | { question_id: string; plan_hash?: never; affected_objects?: never; part_references?: DesignBrief["part_references"] }
  | { question_id?: never; plan_hash: string; affected_objects: DurableAffectedObject[] }
);

export interface StructuredExecutionError {
  category: "user_input" | "user_code" | "cad_kernel" | "validation"
    | "infrastructure" | "timeout" | "resource" | "artifact"
    | "cancellation" | "internal";
  code: string;
  message: string;
  operation_id?: string | null;
  action?: string | null;
  details: Record<string, string | number | boolean | null | string[] | number[]>;
  retryable: boolean;
  evidence: Record<string, string | number | boolean | null>;
}

export interface TaskArtifact {
  id: string;
  revision_id: string;
  artifact_kind: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  download_url: string;
}

export interface DurableTaskSnapshot {
  diagnostic_kind?: "constraint" | "planning" | "geometry";
  recovery_question?: {question_id:string; question:string; part_references?:DesignBrief["part_references"]};
  id: string;
  project_id: string;
  kind: string;
  status: string;
  request_payload: {
    branch_id?: string;
    operation_context?: {
      acceptance_enabled?: boolean;
      requirement_basis?: import("./requirements").RequirementBasis;
      [key: string]: unknown;
    } | null;
    expected_base_revision_id?: string;
    primary?: {
      source_code?: string;
      [key: string]: unknown;
    } | null;
    [key: string]: unknown;
  };
  last_event_sequence: number;
  steps?: { id:string; step_key:string; plan_step_key?:string | null; kind:string; status:string; attempt_count:number;
    error_code?:string | null; error_message?:string | null;
    attempts?:{id:string;attempt_number:number;status:string;error_message?:string | null}[] }[];
  error_code?: string | null;
  error_message?: string | null;
  error?: StructuredExecutionError | null;
  parameters?: CADParameter[];
  parameter_state_sha256?: string | null;
  artifacts?: TaskArtifact[];
  change_set?: {
    id: string;
    status: string;
    base_revision_id: string;
    base_state_version?: number | null;
    candidate_revision_id: string;
    head_revision_id?: string | null;
    objective: string;
  } | null;
  agent?: DurableAgentSnapshotProjection | null;
  confirmation?: DurableConfirmationProjection | null;
}

export type DurableWSMessage =
  | { type: "task_snapshot"; data: DurableTaskSnapshot }
  | { type: "task_event"; data: DurableTaskEvent }
  | {
      type: "task_stream_complete";
      data: {
        workflow_run_id: string;
        status: string;
        last_event_sequence: number;
      };
    }
  | {
      type: "cursor_expired";
      data: { earliest_sequence: number; current_sequence: number };
    };

export type CapabilitySelection = "auto" | "cad" | "dxf";
export type ConnectionState = "connecting" | "connected" | "reconnecting" | "disconnected";
