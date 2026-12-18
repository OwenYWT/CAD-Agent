import type { PanelState } from "../stores/sessionStore";
import type { CloudDocument } from "../types/document";

export type TaskPhase = "needs_input" | "running" | "failed" | "candidate" | "saved";
export const TASK_PHASE_LABELS: Record<TaskPhase,string> = {
  needs_input:"等待补充", running:"执行中", failed:"失败", candidate:"候选待确认", saved:"已保存",
};
export const isActiveTask = (status?: string | null) => ["pending","planning","running","cancelling"].includes(status || "");

/** One projection for the active task. Document sync and the viewed revision are separate facts. */
export function taskState(panel: PanelState, document?: CloudDocument | null) {
  const durable=panel.durable;
  const rejected = !panel.submissionPending && panel.submissionFailure;
  const unconfirmed = rejected && rejected.submission_outcome === 'unknown';
  const snapshot=!panel.submissionPending && !rejected && durable?.snapshot?.id===durable?.workflowRunId ? durable?.snapshot : null;
  const taskId=panel.submissionPending || rejected ? null : durable?.workflowRunId || null;
  const status=panel.submissionPending ? "submitting" : unconfirmed ? "unconfirmed" : rejected ? "rejected" : durable?.taskStatus;
  const result=rejected || (panel.result?.workflow_run_id===taskId ? panel.result : null);
  const modelFiles = Object.entries(panel.result?.files || {}).filter(([kind,url]) =>
    !!url && ["stl","step","fcstd","svg","dxf"].includes(kind.split(":")[0].toLowerCase()));
  const hasArtifacts = !!panel.result?.success && modelFiles.length > 0;
  const hasSaved = Boolean(document?.fcstd || document?.mesh || hasArtifacts && (
    document?.view_mode === 'committed' || document?.view_mode === 'history'
    || !panel.result?.change_set_id && !durable?.changeSetId
  ));
  const error=panel.submissionPending || isActiveTask(status) ? null : snapshot?.error || result?.error || null;
  const errorCode=panel.submissionPending || isActiveTask(status) ? "" : error && ('code' in error ? error.code : error.type) || snapshot?.error_code || "";
  const errorMessage=panel.submissionPending || isActiveTask(status) ? "" : error?.message || snapshot?.error_message
    || (!taskId || ['failed','timed_out'].includes(status || '') ? panel.lastError : '') || "";
  const quota=/ProviderQuotaError|insufficient_quota|额度不足/i.test(errorCode+errorMessage);
  const changeSetId=taskId ? durable?.changeSetId || snapshot?.change_set?.id || result?.change_set_id || null : null;
  const changeStatus=changeSetId ? durable?.changeSetStatus || snapshot?.change_set?.status : undefined;
  const closedChange=changeStatus === "rejected" || changeStatus === "changes_requested" || changeStatus === "rolled_back";
  const resultMatches = !taskId || panel.result?.workflow_run_id === taskId;
  const sameHead = !!document && !!document.head_revision_id &&
    (panel.result?.revision_id ? panel.result.revision_id === document.head_revision_id :
      panel.result?.task_artifacts?.some(a=>a.revision_id === document.head_revision_id &&
        modelFiles.some(([,url])=>url === a.download_url)));
  const requestId = panel.result?.request_id || taskId;
  const modelForRequest = hasArtifacts && !!requestId && modelFiles.some(([,url]) => url.startsWith("/api/files/" + requestId + "/"));
  const savedWithoutReview = !changeSetId && hasSaved && !panel.submissionFailure &&
    (taskId ? status === "succeeded" && resultMatches &&
      (document ? sameHead : !durable?.branchId && modelForRequest)
      : !panel.result?.change_set_id && (document ? !!document.fcstd || !!document.mesh ||
        (document.view_mode === "committed" && document.revision_id === document.head_revision_id &&
         modelFiles.some(([,url])=>url.startsWith("/api/documents/" + document.document_id + "/artifacts/")))
        : modelForRequest));
  const operation=String(snapshot?.request_payload.operation || (snapshot?.kind.endsWith('.modify') ? 'modify' : 'generate'));
  const operationLabel=operation==='modify' ? '修改模型' : operation==='inspect' ? '校验模型' : '首次生成';
  const objective=typeof snapshot?.request_payload.objective==='string' ? snapshot.request_payload.objective
    : panel.messages.filter(m=>m.role==='user').at(-1)?.content || '';
  const recovery = !taskId ? 'request' : snapshot?.request_payload.structured_modification ? 'properties'
    : snapshot?.request_payload.revision_restore ? 'versions'
    : snapshot && !['mcad.agent.v2.generate','mcad.agent.v2.modify'].includes(snapshot.kind) ? 'request' : 'retry';
  let phase: TaskPhase;
  if (panel.submissionPending || isActiveTask(status) || (!taskId && panel.isGenerating)) phase='running';
  else if (unconfirmed) phase='needs_input';
  else if (['failed','timed_out','cancelled'].includes(status || '') || errorMessage) phase='failed';
  else if (status==='waiting_confirmation' || status!=='succeeded' && result?.needs_confirmation) phase='needs_input';
  else if (status==='succeeded' && changeSetId && changeStatus!=='committed' && !closedChange) phase='candidate';
  else if (savedWithoutReview || changeStatus==='committed') phase='saved';
  else phase='needs_input';
  const currentCommit = snapshot?.change_set?.candidate_revision_id || result?.revision_id;
  const viewingOtherHead = !!currentCommit && !!document && currentCommit !== document.head_revision_id;
  const missingResult = phase==='needs_input' && status==='succeeded' && !closedChange;
  const title=phase==='failed' ? status==='cancelled' ? '任务已取消' : status==='timed_out' ? '任务执行超时' : quota ? '模型服务额度不足，本次未生成模型'
    : ['provider_budget_exhausted','agent_work_budget_exhausted','agent_tool_budget_exhausted'].includes(errorCode) ? '本次任务预算已耗尽'
    : errorCode==='provider_cost_bound_unavailable' ? '当前模型缺少可核验的费用上限'
    : errorCode==='repair_capability_unsupported' ? '当前操作暂不支持自动修复'
    : errorCode==='document_operation_in_progress' ? '文档已有任务进行中' : '本次任务失败'
    : phase==='running' ? panel.submissionPending ? '正在提交需求' : status==='cancelling' ? '正在取消任务' : operationLabel
    : phase==='candidate' ? '候选模型已生成，待审阅'
    : changeStatus==='rolled_back' ? '版本已回滚'
    : changeStatus==='rejected' ? '候选已拒绝，未保存'
    : changeStatus==='changes_requested' ? '已请求修改，候选未保存'
    : missingResult ? '任务已结束，尚未确认模型结果'
    : phase==='saved' ? viewingOtherHead ? "模型已保存" : '模型已保存为当前版本' : unconfirmed ? '等待确认任务是否受理'
    : snapshot?.confirmation?.question_id ? '等待回答设计问题' : snapshot?.confirmation?.plan_hash ? '执行计划等待确认' : '等待补充需求';
  const failedSteps=(snapshot?.steps || []).filter(step=>['failed','timed_out'].includes(step.status) && step.error_message);
  const originalModelFailure=failedSteps.find(step=>['agent_freecad_operations','agent_model','agent_modeling'].includes(step.kind)) || null;
  const repairFailure=failedSteps.filter(step=>step.kind.includes('repair')).at(-1) || null;
  const repairFailureMessage=/^agent_freecad_repair_(budget_exhausted|no_progress)$/.test(errorCode) ||
    ['provider_budget_exhausted','agent_work_budget_exhausted','agent_tool_budget_exhausted'].includes(errorCode)
    ? errorMessage : repairFailure?.error_message || (originalModelFailure &&
    /constraint_|repair_/.test(errorCode) && errorMessage!==originalModelFailure.error_message ? errorMessage : '');
  const label=status==='cancelled' ? '已取消' : status==='timed_out' ? '已超时'
    : closedChange ? title : missingResult ? '结果待核对' : TASK_PHASE_LABELS[phase];
  // History is offered for explicit selection. Only the retry control reuses
  // the original task, regardless of what the user types in the composer.
  const previousRequests = phase === "failed" && (recovery === "request" || recovery === "retry")
    ? [...new Set(panel.messages.filter(m => m.role === "user" && m.content.trim() && m.content !== objective)
        .map(m => m.content).reverse())] : [];
  return {phase,label,title,closedChange,missingResult,taskId,status,operationLabel,hasSaved,quota,errorCode,errorMessage,error,snapshot,recovery,previousRequests,
    running:phase==='running',changeSetId,changeStatus,
    objective,originalModelFailure,repairFailureMessage};
}
