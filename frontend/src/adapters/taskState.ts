import type { PanelState } from "../stores/sessionStore";
import type { CloudDocument } from "../types/document";

export type TaskPhase = "needs_input" | "running" | "failed" | "candidate" | "saved";
export const TASK_PHASE_LABELS: Record<TaskPhase,string> = {
  needs_input:"等待补充", running:"执行中", failed:"失败", candidate:"候选待确认", saved:"已保存",
};
export const isActiveTask = (status?: string | null) => ["pending","planning","running","cancelling"].includes(status || "");

export function isContinuationOnly(text: string) {
  const intent=text.trim().replace(/^当前上下文：[^。\n]{1,40}。请先限定修改范围，再执行以下请求并验证结果：/,'').trim();
  return /^(继续|重试|再试一次|continue|retry)[。.!！\s]*$/i.test(intent);
}

/** One projection for the active task. Document sync and the viewed revision are separate facts. */
export function taskState(panel: PanelState, document?: CloudDocument | null) {
  const durable=panel.durable;
  const rejected = !panel.submissionPending && panel.submissionFailure;
  const unconfirmed = rejected && rejected.submission_outcome === 'unknown';
  const snapshot=!panel.submissionPending && !rejected && durable?.snapshot?.id===durable?.workflowRunId ? durable?.snapshot : null;
  const taskId=panel.submissionPending || rejected ? null : durable?.workflowRunId || null;
  const status=panel.submissionPending ? "submitting" : unconfirmed ? "unconfirmed" : rejected ? "rejected" : durable?.taskStatus;
  const result=rejected || (panel.result?.workflow_run_id===taskId ? panel.result : null);
  const hasArtifacts = Boolean(panel.result?.success && Object.values(panel.result.files || {}).some(Boolean));
  const hasSaved = Boolean(document?.fcstd || hasArtifacts && (
    document?.view_mode === 'committed' || document?.view_mode === 'history'
    || !panel.result?.change_set_id && !durable?.changeSetId
  ));
  const error=panel.submissionPending || isActiveTask(status) ? null : snapshot?.error || result?.error || null;
  const errorCode=panel.submissionPending || isActiveTask(status) ? "" : error && ('code' in error ? error.code : error.type) || snapshot?.error_code || "";
  const errorMessage=panel.submissionPending || isActiveTask(status) ? "" : error?.message || snapshot?.error_message
    || (!taskId || ['failed','timed_out'].includes(status || '') ? panel.lastError : '') || "";
  const quota=/ProviderQuotaError|insufficient_quota|额度不足/i.test(errorCode+errorMessage);
  const changeStatus=durable?.changeSetStatus || snapshot?.change_set?.status;
  const operation=String(snapshot?.request_payload.operation || (snapshot?.kind.endsWith('.modify') ? 'modify' : 'generate'));
  const operationLabel=operation==='modify' ? '修改模型' : operation==='inspect' ? '校验模型' : '首次生成';
  const objective=typeof snapshot?.request_payload.objective==='string' ? snapshot.request_payload.objective
    : panel.messages.filter(m=>m.role==='user').at(-1)?.content || '';
  const continuationOnly=isContinuationOnly(objective);
  // Only offer current-panel user text for review; never rewrite a persisted task
  // or infer a design from assistant replies, labels, or another panel's history.
  const recoveryObjective=continuationOnly ? panel.messages.filter(m=>m.role==='user' && m.content.trim() && !isContinuationOnly(m.content)).at(-1)?.content || '' : objective;
  const recovery = !taskId ? 'request' : snapshot?.request_payload.structured_modification ? 'properties'
    : snapshot?.request_payload.revision_restore ? 'versions'
    : continuationOnly ? 'request'
    : snapshot && !['mcad.agent.v2.generate','mcad.agent.v2.modify'].includes(snapshot.kind) ? 'request' : 'retry';
  let phase: TaskPhase;
  if (panel.submissionPending || isActiveTask(status) || (!taskId && panel.isGenerating)) phase='running';
  else if (unconfirmed) phase='needs_input';
  else if (['failed','timed_out','cancelled'].includes(status || '') || errorMessage) phase='failed';
  else if (status==='waiting_confirmation' || status!=='succeeded' && result?.needs_confirmation) phase='needs_input';
  else if (status==='succeeded' && durable?.changeSetId && !['committed','rejected','changes_requested','rolled_back'].includes(changeStatus || '')) phase='candidate';
  else if (hasSaved || changeStatus==='committed') phase='saved';
  else phase='needs_input';
  const title=phase==='failed' ? status==='cancelled' ? '任务已取消' : quota ? '模型服务额度不足，本次未生成模型'
    : ['provider_budget_exhausted','agent_work_budget_exhausted','agent_tool_budget_exhausted'].includes(errorCode) ? '本次任务预算已耗尽'
    : errorCode==='provider_cost_bound_unavailable' ? '当前模型缺少可核验的费用上限'
    : errorCode==='repair_capability_unsupported' ? '当前操作暂不支持自动修复'
    : errorCode==='document_operation_in_progress' ? '文档已有任务进行中' : '本次任务失败'
    : phase==='running' ? panel.submissionPending ? '正在提交需求' : status==='cancelling' ? '正在取消任务' : operationLabel
    : phase==='candidate' ? '模型已生成，候选待确认'
    : phase==='saved' ? '模型已保存为当前版本' : unconfirmed ? '等待确认任务是否受理'
    : snapshot?.confirmation?.question_id ? '等待回答设计问题' : snapshot?.confirmation?.plan_hash ? '执行计划等待确认' : '等待补充需求';
  const failedSteps=(snapshot?.steps || []).filter(step=>['failed','timed_out'].includes(step.status) && step.error_message);
  const originalModelFailure=failedSteps.find(step=>['agent_freecad_operations','agent_model','agent_modeling'].includes(step.kind)) || null;
  const repairFailure=failedSteps.filter(step=>step.kind.includes('repair')).at(-1) || null;
  const repairFailureMessage=/^agent_freecad_repair_(budget_exhausted|no_progress)$/.test(errorCode) ||
    ['provider_budget_exhausted','agent_work_budget_exhausted','agent_tool_budget_exhausted'].includes(errorCode)
    ? errorMessage : repairFailure?.error_message || (originalModelFailure &&
    /constraint_|repair_/.test(errorCode) && errorMessage!==originalModelFailure.error_message ? errorMessage : '');
  return {phase,label:TASK_PHASE_LABELS[phase],title,taskId,status,operationLabel,hasSaved,quota,errorCode,errorMessage,error,snapshot,recovery,continuationOnly,recoveryObjective,
    running:phase==='running',changeSetId:durable?.changeSetId || null,changeStatus,
    objective,originalModelFailure,repairFailureMessage};
}
