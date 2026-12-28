import type { PanelState } from "../stores/sessionStore";
import type { CloudDocument } from "../types/document";

const ERROR_CODE_LABELS: Record<string, string> = {
  agent_plan_backend_mismatch: "建模计划与执行后端不匹配",
  invalid_edge_selection_mode: "边选择方式无效",
  topology_resolution_failed: "拓扑选择无法解析",
  topology_target_mismatch: "拓扑选择对象不匹配",
  sketch_malformed_constraint: "草图约束格式无效",
  sketch_redundant_constraints: "草图约束冗余",
  sketch_conflicting_constraints: "草图约束冲突",
  sketch_under_constrained: "草图尚未完全约束",
  sketch_solver_failed: "草图求解失败",
  parameter_state_stale: "参数状态已过期",
  parameter_state_missing: "缺少参数状态",
  parameter_duplicate_update: "参数修改存在重复项",
  parameter_not_editable: "参数不可编辑",
  parameter_value_type_invalid: "参数值类型无效",
  parameter_property_type_changed: "参数属性类型已变化",
  parameter_value_out_of_range: "参数值超出有效范围",
  subtractive_feature_no_effect: "减材特征没有移除材料",
  bom_input_missing: "BOM 输入缺失",
  bom_input_ambiguous: "BOM 输入不唯一",
  bom_input_integrity_failed: "BOM 输入完整性校验失败",
  bom_input_query_failed: "BOM 输入读取失败",
  bom_runtime_unsupported: "当前运行时不支持原生 BOM",
  bom_source_not_assembly: "BOM 来源不是有效装配体",
  bom_source_hierarchy_lost: "BOM 来源层级已丢失",
  bom_source_geometry_mismatch: "BOM 部件与装配几何不一致",
  bom_generation_failed: "BOM 生成失败",
  bom_empty: "BOM 没有部件行",
  bom_seal_failed: "BOM 产物封存失败",
  bom_seal_timed_out: "BOM 产物封存超时",
  sandbox_protocol_error: "隔离运行时响应无效",
  freecad_internal_error: "FreeCAD 内部错误",
};

const configurationCodes = new Set(["ProviderConfigurationError", "ProviderAuthenticationError", "ProviderPermissionError", "provider_configuration"]);
const quotaCodes = new Set(["ProviderQuotaError", "insufficient_quota", "provider_quota_exhausted"]);

// Earlier workers exposed credential setup failures as RuntimeError. Keep
// these exact diagnostics readable without inspecting prompts or choosing a provider.
const missingCredentials = new Set([
  "DEEPSEEK_API_KEY is required for DeepSeek Flash",
  "DEEPSEEK_API_KEY is required when LLM_PROVIDER=deepseek",
  "MOONSHOT_API_KEY is required when LLM_PROVIDER=moonshot",
  "AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY are required for Azure OpenAI operations",
  "LLM credentials are required: set Azure OpenAI variables when LLM_PROVIDER=azure, MOONSHOT_API_KEY when LLM_PROVIDER=moonshot, or DASHSCOPE_API_KEY when LLM_PROVIDER=openai_compatible",
]);

export function failurePresentation(code: string, message = "") {
  const prefix = "RuntimeError: ";
  const configuration = configurationCodes.has(code) ||
    (code === "RuntimeError" && missingCredentials.has(message.startsWith(prefix) ? message.slice(prefix.length) : message));
  const quota = quotaCodes.has(code);
  const title = quota ? "模型服务额度不足，本次未生成模型"
    : configuration ? "模型服务配置不可用，请联系管理员"
    : ["provider_budget_exhausted","agent_work_budget_exhausted","agent_tool_budget_exhausted"].includes(code) ? "本次任务预算已耗尽"
    : code === "provider_cost_bound_unavailable" ? "当前模型缺少可核验的费用上限"
    : code === "repair_capability_unsupported" ? "当前操作暂不支持自动修复"
    : code === "document_operation_in_progress" ? "文档已有任务进行中"
    : code === "worker_unavailable" ? "建模服务暂未就绪，请稍后重试"
    : code === "ProviderStreamInterrupted" ? "模型响应中断，本次未自动重发"
    : ["ProviderConnectionError","APIConnectionError","ProviderIdleTimeout","APITimeoutError","provider_unavailable"].includes(code) ? "模型服务连接中断，请稍后重试"
    : ERROR_CODE_LABELS[code] || "本次任务失败";
  return {title,quota,configuration};
}

export type TaskPhase = "needs_input" | "running" | "failed" | "cancelled" | "candidate" | "saved";
export const TASK_PHASE_LABELS: Record<TaskPhase,string> = {
  needs_input:"等待补充", running:"执行中", failed:"失败", cancelled:"已取消", candidate:"候选待确认", saved:"已保存",
};
export const isActiveTask = (status?: string | null) => ["pending","planning","running","cancelling"].includes(status || "");

/** Only the current task card owns the live reply. Keep older turns in their original order. */
export function taskHistory(
  {messages, submissionFailure, retryParents}: Pick<PanelState, "messages" | "submissionFailure" | "retryParents">,
  taskId: string | null,
  pendingRequest: boolean,
) {
  const seen = new Set<string>();
  const retried = new Set(Object.values(retryParents ?? {}));
  return messages.flatMap((message, index) => {
    const result = message.result;
    const id = result?.workflow_run_id;
    // Restored cancellations can carry the same fallback text as a failure.
    const cancelled = result?.task_status === "cancelled";
    const failed = result?.success === false && !result.needs_confirmation && !cancelled;
    const stopped = failed || cancelled;
    if (result && result === submissionFailure && !pendingRequest) return [];
    if (id) {
      if (message.role === "assistant" && retried.has(id)) return [];
      const key = JSON.stringify([id, stopped ? "stopped" : message.content]);
      if (seen.has(key) || (id === taskId && !pendingRequest && result.task_status !== "waiting_confirmation"
        && (stopped || message.content === "CAD 模型已生成" || message.content === "任务已取消"))) return [];
      seen.add(key);
    }
    const summary = cancelled ? "此前任务已取消"
      : !failed ? message.content
      : result.submission_outcome === "rejected" ? "此前请求未被受理"
      : result.task_status === "timed_out" ? "此前任务超时" : "此前任务失败";
    return [{message, index, summary, folded: stopped && !!(id || result?.error)}];
  });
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
  const failure = failurePresentation(errorCode, errorMessage);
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
  else if (status === 'cancelled') phase='cancelled';
  else if (['failed','timed_out'].includes(status || '') || errorMessage) phase='failed';
  else if (status==='waiting_confirmation' || status!=='succeeded' && result?.needs_confirmation) phase='needs_input';
  else if (status==='succeeded' && changeSetId && changeStatus!=='committed' && !closedChange) phase='candidate';
  else if (savedWithoutReview || changeStatus==='committed') phase='saved';
  else phase='needs_input';
  const currentCommit = snapshot?.change_set?.candidate_revision_id || result?.revision_id;
  const viewingOtherHead = !!currentCommit && !!document && currentCommit !== document.head_revision_id;
  const missingResult = phase==='needs_input' && status==='succeeded' && !closedChange;
  const waitingForSave = phase === "candidate" && changeStatus === "accepted";
  const title=phase==='cancelled' ? '任务已取消'
    : phase==='failed' ? status==='timed_out' ? '任务执行超时' : rejected ? '请求未被受理' : failure.title
    : phase==='running' ? panel.submissionPending ? '正在提交需求' : status==='cancelling' ? '正在取消任务' : operationLabel
    : waitingForSave ? '候选已接受，等待保存'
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
  const label=waitingForSave ? "已接受，等待保存" : status==='cancelled' ? '已取消' : status==='timed_out' ? '已超时'
    : closedChange ? title : missingResult ? '结果待核对' : TASK_PHASE_LABELS[phase];
  // History is offered for explicit selection. Only the retry control reuses
  // the original task, regardless of what the user types in the composer.
  const canRecover = phase === 'failed' || phase === 'cancelled';
  const retrying = phase === "running" && status !== "cancelling" && !!taskId && !!panel.retryParents?.[taskId];
  const previousRequests = canRecover && (recovery === "request" || recovery === "retry")
    ? [...new Set(panel.messages.filter(m => m.role === "user" && m.content.trim() && m.content !== objective)
        .map(m => m.content).reverse())] : [];
  return {phase,label,title,canRecover,closedChange,missingResult,taskId,status,operationLabel,hasSaved,waitingForSave,quota:failure.quota,configuration:failure.configuration,errorCode,errorMessage,error,snapshot,recovery,previousRequests,
    running:phase==='running',retrying,changeSetId,changeStatus,
    objective,originalModelFailure,repairFailureMessage};
}
