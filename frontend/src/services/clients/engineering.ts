import { authFetch } from "../../auth";
import type { EngineeringTaskSummary, EngineeringResult, EngineeringField, EngineeringTask, CamToolpath } from "../../types/engineeringTask";
import { validateEngineeringField } from "../../adapters/engineeringField";
import { validateCamToolpath } from "../../adapters/camToolpath";
import type { CloudDocument } from "../../types/document";
import { API_BASE, EngineeringApiError, readJson } from "./http";
import { readEngineeringFieldData } from "./artifacts";

function deadline(signal?: AbortSignal) {
  const timeout = AbortSignal.timeout(20000);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

const hasText = (value: unknown) => typeof value === "string" && !!value.trim();

export async function listEngineeringTasks(documentId: string, signal?: AbortSignal): Promise<EngineeringTaskSummary[]> {
  let result: {tasks: EngineeringTaskSummary[]};
  try {
    result = await readJson(await authFetch(`${API_BASE}/api/documents/${documentId}/engineering`, {signal:deadline(signal)}), '工程任务加载失败');
  } catch (error) {
    if (error instanceof DOMException && error.name === "TimeoutError") throw new Error("工程任务读取超时，请重试");
    throw error;
  }
  if (!Array.isArray(result?.tasks) || result.tasks.some(item =>
    !hasText(item?.status) || !hasText(item.workflow_run_id) || !hasText(item.source_revision_id) ||
    !hasText(item.task_kind) || !Number.isSafeInteger(item.source_state_version) ||
    (item.error_message != null && typeof item.error_message !== "string") ||
    (["linear_static","contour_milling"].includes(item.task_kind) && !hasText(item.task?.component_name)))) {
    throw new Error("工程任务列表不完整，请重试");
  }
  return result.tasks;
}

export async function submitEngineeringTask(document: CloudDocument, task: EngineeringTask, idempotencyKey: string) {
  try {
    const response = await authFetch(API_BASE + "/api/documents/" + document.document_id + "/engineering", {
      method: "POST", signal: AbortSignal.timeout(30000), headers: {"Content-Type":"application/json"},
      body: JSON.stringify({task, idempotency_key: idempotencyKey,
        expected_revision_id: document.head_revision_id, expected_state_version: document.state_version}),
    });
    const receipt = await readJson<{workflow_run_id: string}>(response, "工程计算提交失败");
    if (hasText(receipt?.workflow_run_id)) return receipt;
  } catch (error) {
    if (error instanceof EngineeringApiError) throw error;
  }
  // A missing receipt can also follow a successful write. The caller keeps the request key.
  throw new Error("计算提交状态未确认，请刷新任务列表");
}

export async function readEngineeringResult(documentId: string, taskId: string, signal?: AbortSignal): Promise<EngineeringResult> {
  const result = await readJson<EngineeringResult>(await authFetch(`${API_BASE}/api/documents/${documentId}/engineering/${taskId}`, {signal:deadline(signal)}), '工程结果加载失败');
  if (result?.workflow_run_id !== taskId || !hasText(result.source_revision_id) ||
      !result.artifacts?.engineering_field || !hasText(result.report?.component_name)) {
    throw new Error("工程结果缺失或任务不匹配");
  }
  return result;
}

export async function readEngineeringField(ref: EngineeringResult['artifacts']['engineering_field'], signal?: AbortSignal): Promise<EngineeringField> {
  return validateEngineeringField(await readEngineeringFieldData(ref,signal) as EngineeringField);
}

export async function readCamToolpath(ref: EngineeringResult['artifacts']['engineering_field'], signal?: AbortSignal): Promise<CamToolpath> {
  return validateCamToolpath(await readEngineeringFieldData(ref,signal) as CamToolpath);
}

export interface NativeMeasurementRequest {
  kind: 'native_measure'; component_name: string; measurement: 'volume' | 'solid_count' | 'face_distance' | 'circle_diameter'|'component_clearance'|'intersection_volume'|'axial_sweep_intersection';
  other_component_name?: string; travel_mm?: number;
  selectors: NonNullable<import('../../types/document').SelectionContext['topology_selector']>[];
}
export async function submitNativeMeasurement(document: CloudDocument, task: NativeMeasurementRequest, idempotencyKey: string) {
  return readJson<{workflow_run_id: string}>(await authFetch(`${API_BASE}/api/documents/${document.document_id}/engineering`, {
    method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ task, idempotency_key: idempotencyKey,
      expected_revision_id: document.revision_id, expected_state_version: document.state_version }),
  }), '原生测量提交失败');
}
export async function readNativeMeasurement(documentId: string, taskId: string, signal?: AbortSignal) {
  return readJson<{ source_revision_id: string; report: { status: 'measured'; value: number; unit: string; method: string } }>(await authFetch(`${API_BASE}/api/documents/${documentId}/engineering/${taskId}`, { signal }), '原生测量读取失败');
}
