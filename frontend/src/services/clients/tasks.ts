import { authFetch } from "../../auth";
import type { DurableTaskEvent, DurableTaskSnapshot } from "../../types";
import { API_BASE } from "./http";
import { readJson } from "./http";
import type { RequirementIntakePreview } from "../../types/requirements";

export async function previewRequirements(objective: string, signal?: AbortSignal): Promise<RequirementIntakePreview> {
  return readJson(await authFetch(`${API_BASE}/api/tasks/requirements/preview`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({objective}), signal,
  }), '需求读取失败，可手动填写尺寸后继续');
}

export async function cancelEngineeringTask(taskId: string): Promise<void> {
  await readJson(await authFetch(`${API_BASE}/api/tasks/${taskId}/cancel`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({reason:'用户取消工程计算'})}), '取消工程任务失败');
}

export interface DurableTaskEventPage {
  workflow_run_id: string;
  events: DurableTaskEvent[];
  after_sequence: number;
  next_cursor: number;
  earliest_sequence: number;
  current_sequence: number;
  has_more: boolean;
}

export async function getDurableTaskSnapshot(
  workflowRunId: string,
): Promise<DurableTaskSnapshot> {
  const response = await authFetch(
    `${API_BASE}/api/tasks/${encodeURIComponent(workflowRunId)}/snapshot`,
  );
  return readJson<DurableTaskSnapshot>(response, "任务状态加载失败");
}

export async function listDurableTaskEvents(
  workflowRunId: string,
  afterSequence: number,
): Promise<DurableTaskEventPage> {
  const query = new URLSearchParams({
    after_sequence: String(afterSequence),
    limit: "100",
  });
  const response = await authFetch(
    `${API_BASE}/api/tasks/${encodeURIComponent(workflowRunId)}/events?${query}`,
  );
  return readJson<DurableTaskEventPage>(response, "任务事件加载失败");
}

export interface DurableConfirmationResult {
  workflow_run_id: string;
  accepted: boolean;
  status: "signal_delivered";
}

export async function confirmDurableTask(
  workflowRunId: string,
  accepted: boolean,
  note = "",
  questionId?: string,
  planHash?: string,
): Promise<DurableConfirmationResult> {
  const response = await authFetch(
    `${API_BASE}/api/tasks/${encodeURIComponent(workflowRunId)}/confirmation`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accepted, note, ...(questionId ? {question_id:questionId} : {}), ...(planHash ? {plan_hash:planHash} : {}) }),
    },
  );
  return readJson<DurableConfirmationResult>(response, "任务确认失败");
}

export async function retryDurableTask(workflowRunId:string,idempotencyKey:string, reply?:{question_id:string;answer:string}) {
  const response=await authFetch(`${API_BASE}/api/tasks/${encodeURIComponent(workflowRunId)}/retry`,{
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({idempotency_key:idempotencyKey,...reply}),
  });
  return readJson<{workflow_run_id:string;project_id:string;branch_id:string;expected_base_revision_id:string;status:string}>(response,"重试提交失败");
}

export interface TaskValidationEvidence {
  evidence_id:string; evidence_hash:string; workflow_run_id:string;
  staging_manifest_id:string; revision_id:string | null; selected_for_revision:boolean;
  gate:string; mode:string; outcome:string; report:Record<string,unknown>;
}

export async function getTaskValidationEvidence(taskId:string,evidenceId:string) {
  return readJson<TaskValidationEvidence>(await authFetch(
    `${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/validations/${encodeURIComponent(evidenceId)}`,
  ),'检查证据读取失败');
}

import type { SketchGeometry, SketchConstraint } from "../../types/sketch";
export interface Diagnostic {
  sha256: string; base_revision_id: string; task_status: string;
  requirement_bindings?:Array<{sketch:string;logical_constraint_id:string;dimension_role:string;geometry_index:number;check_id:string;source_kind:string;binding_status:string}>;protection_note?:string;
  snapshot: { failed_operation_id: string; valid_checkpoint: false; failure: { code: string; message: string };
    operations: { operation_id: string; status: string }[];
    sketches: { name: string; geometry: SketchGeometry[]; constraints: (SketchConstraint & { logical_id: string; origin: string; operation_id: string | null })[]; solver: Record<string, unknown> }[] };
}

export async function getFailureDiagnostic(taskId: string): Promise<Diagnostic> {
  return readJson(await authFetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/diagnostic`), "失败现场读取失败");
}

export async function getTakeoverBaseline(taskId: string): Promise<{ sketches: Array<{name: string; feature_id: string | null}> }> {
  return readJson(await authFetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/takeover-baseline`), "暂时不能接管");
}
