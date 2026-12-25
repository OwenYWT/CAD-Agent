import { authFetch } from "../../auth";
import type { ChangeSetActionResult, DurableChangeSetDetail } from "../../types/engineering";
import { API_BASE } from "./http";
import { readJson } from "./http";

export async function getDurableChangeSet(
  changeSetId: string, signal?: AbortSignal,
): Promise<DurableChangeSetDetail> {
  const response = await authFetch(
    `${API_BASE}/api/change-sets/${encodeURIComponent(changeSetId)}`,
    {signal: signal ?? AbortSignal.timeout(15000)},
  );
  const detail = await readJson<DurableChangeSetDetail>(response, "变更审查加载失败");
  if (detail?.id !== changeSetId) throw new Error("返回的候选版本不匹配，请重新加载");
  return detail;
}

async function changeSetAction(
  changeSetId: string,
  action: "accept" | "reject" | "request-change" | "commit" | "rollback",
  note?: string,
  intent?: 'note' | 'candidate' | 'base',
): Promise<ChangeSetActionResult> {
  const response = await authFetch(
    `${API_BASE}/api/change-sets/${encodeURIComponent(changeSetId)}/${action}`,
    {
      method: "POST",
      signal: AbortSignal.timeout(20000),
      headers: { "Content-Type": "application/json" },
      body: action === "commit" ? undefined : JSON.stringify({ note: note || "", ...(intent === 'note' ? { note_only: true } : {}), ...(intent === 'candidate' ? { continue_from_candidate: true } : {}) }),
    },
  );
  const result = await readJson<ChangeSetActionResult>(response, "变更操作失败");
  if (result?.change_set_id !== changeSetId || !result.status) throw new Error("变更操作回执不匹配，请重新核对");
  return result;
}

export const acceptDurableChangeSet = (id: string, note = "") =>
  changeSetAction(id, "accept", note);

export const rejectDurableChangeSet = (id: string, note: string) =>
  changeSetAction(id, "reject", note);

export const requestDurableChangeSetModification = (id: string, note: string, intent: 'note' | 'candidate' | 'base') =>
  changeSetAction(id, "request-change", note, intent);

export const commitDurableChangeSet = (id: string) =>
  changeSetAction(id, "commit");

export const rollbackDurableChangeSet = (id: string, note = "") =>
  changeSetAction(id, "rollback", note);
