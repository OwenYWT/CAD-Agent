import { useState, type ReactNode } from "react";
import TaskProgressLine, {type FeatureLinks} from "./TaskProgressLine";
import {progressLabels, summarizeChecks, taskProgress, type ProgressRecord, type ProgressSource, type TaskProgress} from "../../adapters/taskProgress";
import type { taskState } from "../../adapters/taskState";
import { useI18n } from "../../i18n/I18nContext";
import { engineeringTaskEventLabel } from "../../utils/engineeringLabels";
import { getTaskValidationEvidence, type TaskValidationEvidence } from "../../services/clients/tasks";
import { engineeringMeasurements, engineeringSourceContext, engineeringVerificationNotices } from "../../adapters/engineeringMeasurements";
import FailureDiagnostic from "./FailureDiagnostic";

const STATUS: Record<string,string> = {succeeded:'已完成',success:'已完成',failed:'失败',cancelled:'已取消',timed_out:'超时'};
const GATES: Record<string,string> = {geometry:'几何检查',visual:'外观检查',dfm:'制造条件检查',artifact_integrity:'文件完整性',bom:'物料清单检查'};
const outcomeLabel = (outcome: string) => outcome === "passed" ? "通过" : outcome === "failed" ? "未通过" : "未验证";

function EvidenceReport({evidence}: {evidence: TaskValidationEvidence}) {
  const sourceContext = engineeringSourceContext(evidence.report);
  return <div data-testid="validation-evidence">
    <p>{evidence.selected_for_revision ? `检查已绑定版本：${evidence.revision_id}` : '检查对象：执行中的中间产物，未作为最终版本的检查证据。'}</p>
    <p>对象清单：{evidence.staging_manifest_id}</p>
    {sourceContext ? <div data-testid="engineering-source-context">
      <p>验收范围：{sourceContext.scope}。外部桌板尺寸用于检查夹口净空。</p>
      {sourceContext.references.map((quote,i) => <p key={i}>尺寸依据：{quote}</p>)}
      <p>未验证：{sourceContext.unverified.join('、') || '未记录'}。</p>
    </div> : null}
    {engineeringVerificationNotices(evidence.report).map((notice,i) => <div key={i} data-testid="engineering-verification-notice">
      <p>未验证：{notice.message}</p>
      {notice.references.map((quote,j) => <p key={j}>需求依据：{quote}</p>)}
    </div>)}
    {engineeringMeasurements(evidence.report).map(check => <div key={check.id} className="my-2 border-l-2 pl-2" data-testid="engineering-measurement">
      <strong>{check.description} · {check.outcome}</strong>
      <p>目标：{check.expected}；{check.measuredLabel}：{check.measured}</p>
      {typeof check.tolerance === 'number' ? <p>允许偏差：±{check.tolerance}</p> : null}
      {typeof check.tolerance === 'string' ? <p>允许偏差：{check.tolerance}</p> : null}
      <p>量测方法：{check.method}</p>
    </div>)}
    {evidence.report.expected_dimensions_mm ? <p>检查采用的尺寸：{JSON.stringify(evidence.report.expected_dimensions_mm)} mm</p> : null}
    {Array.isArray(evidence.report.evaluated_rule_ids) ? <p>已执行规则：{evidence.report.evaluated_rule_ids.join('、') || '未提供'}</p> : null}
    {Array.isArray(evidence.report.unevaluated_rule_ids) && evidence.report.unevaluated_rule_ids.length ? <p>未验证规则：{evidence.report.unevaluated_rule_ids.join('、')}</p> : null}
    <p>这些检查不构成实物适配验证。</p>
    <details><summary>量测与规则原文</summary><pre className="whitespace-pre-wrap break-words">{JSON.stringify(evidence.report,null,2)}</pre></details>
    <details><summary>服务器已核对的证据哈希</summary><code>{evidence.evidence_hash}</code></details>
  </div>;
}

type Check = NonNullable<ProgressRecord["check"]>;
type EvidenceRequest = { id: string; evidence?: TaskValidationEvidence; error?: string };

function ValidationEvidenceDetails({taskId, checks, initial}: {taskId: string; checks: Check[]; initial: Check}) {
  const {translate} = useI18n();
  const [request, setRequest] = useState<EvidenceRequest | null>(null);
  const selected = checks.find(check => check.evidence_id === request?.id);
  const load = async (id: string) => {
    const pending = {id};
    setRequest(pending);
    // A user can switch checks or close the report while an earlier request is in flight.
    try {
      const evidence = await getTaskValidationEvidence(taskId, id);
      setRequest(current => current === pending ? {id, evidence} : current);
    } catch (cause) {
      const error = cause instanceof Error ? cause.message : "检查证据读取失败";
      setRequest(current => current === pending ? {id, error} : current);
    }
  };
  return <>
    <button className="ww-evidence-toggle" type="button" aria-expanded={!!selected}
      aria-label={selected ? "收起检查依据" : "查看检查对象、版本与规则"}
      onClick={() => selected ? setRequest(null) : void load(initial.evidence_id)}>
      {selected ? "收起依据" : "查看依据"}
    </button>
    {selected && request && <div className="ww-evidence-panel">
      <select aria-label="选择检查记录" value={request.id} onChange={event => void load(event.target.value)}>
        {checks.map((check, index) => <option key={check.evidence_id} value={check.evidence_id} data-i18n-skip>
          {index + 1}. {translate(GATES[check.gate] || check.gate)} · {translate(outcomeLabel(check.outcome))} · {translate(check.mode === "required" ? "必需检查" : "参考检查")}
        </option>)}
      </select>
      {selected.issues.length > 0 && <p data-i18n-skip>{selected.issues.join("；")}</p>}
      {request.evidence ? <EvidenceReport evidence={request.evidence}/> : request.error ?
        <p role="alert">{request.error} <button type="button" className="ww-evidence-toggle" onClick={() => void load(request.id)}>重试</button></p> :
        <p role="status">正在核对检查证据…</p>}
    </div>}
  </>;
}

function ProgressSummary({highlights, taskId, checks, summary}: {
  highlights: TaskProgress["highlights"]; taskId: string | null; checks: Check[]; summary: ReturnType<typeof summarizeChecks>;
}) {
  const {locale, translate} = useI18n();
  return <div className="ww-progress-body">
    {highlights.length > 0 && <ol className="ww-progress-steps" aria-label="最近步骤">
      {highlights.map(({kind,status}) => {
        const label = progressLabels[kind]?.name || engineeringTaskEventLabel(kind);
        return <li key={kind} data-outcome={status}>
          <span>{label === kind ? "建模步骤" : label}</span>
          <span className={status === "succeeded" || status === "success" ? "sr-only" : "ww-step-state"}>{STATUS[status]}</span>
        </li>;
      })}
    </ol>}
    {summary.initial && <div className="ww-check-summary">
      {summary.repeated && <span>最新结果</span>}
      {[...summary.groups].map(([outcome, gates]) => <span key={outcome} data-outcome={outcome} data-i18n-skip>
        {gates.length === 1 ? translate(GATES[gates[0]] || "工程检查") : locale === "en" ? `${gates.length} checks` : `${gates.length} 项检查`}
        {locale === "en" ? " · " : ""}{translate(outcomeLabel(outcome))}
      </span>)}
      {taskId && <ValidationEvidenceDetails taskId={taskId} checks={checks} initial={summary.initial}/>}
    </div>}
  </div>;
}

export default function TaskCard({task,currentStep,stepHistory,links,pendingText,cancelPending,onRefresh,onRetry,onRecover,onTakeover,onCancel,onReview,children,composerHasStop=false,isAdmin=false,canModify=true,canControlTask=canModify}:ProgressSource & {
  canControlTask?:boolean; cancelPending?:boolean; links?:FeatureLinks; pendingText?:string; onRefresh?:()=>void;
  task:ReturnType<typeof taskState>;onRetry?:()=>Promise<void>;onRecover?:(request?:string)=>void;onTakeover?:(featureId?:string)=>void;onCancel?:()=>void;onReview?:()=>void;isAdmin?:boolean;canModify?:boolean;composerHasStop?:boolean;children?:ReactNode;
}) {
  const [retrying,setRetrying]=useState(false);const [error,setError]=useState('');const [contact,setContact]=useState(false);const [copied,setCopied]=useState(false);
  const retry=async()=>{if(!onRetry || retrying)return;setRetrying(true);setError('');try{await onRetry();}catch(e){setError(e instanceof Error?e.message:'重试提交失败');}finally{setRetrying(false);}};
  const snapshot=task.snapshot;
  const designOnly = snapshot?.request_payload.operation_context?.acceptance_enabled === false;
  const errorDetails = task.error?.details || {};
  const operationId = task.error && 'operation_id' in task.error ? task.error.operation_id : errorDetails.operation_id;
  const action = task.error && 'action' in task.error ? task.error.action : errorDetails.action;
  const copy=async()=>{try{await navigator.clipboard.writeText(`CAD 任务故障\n任务：${task.taskId}\n需求：${task.objective}\n错误：${task.errorCode}\n${task.errorMessage}`);setCopied(true);}catch{setError('无法访问剪贴板，请展开错误详情后手动复制。');}};
  const needsAdmin = task.quota || task.configuration;
  const {line, highlights} = taskProgress(task,currentStep,stepHistory);
  const risks = snapshot?.agent?.risk_summary?.issue_count;
  const checks = snapshot?.agent?.validations ?? [];
  const summary = summarizeChecks(checks);
  const hasRisk = (typeof risks === "number" && risks > 0) || summary.hasRisk;
  const progress = pendingText && task.running && task.status!=="submitting" && task.status!=="cancelling"
    ? {text:pendingText,sequence:0,animate:false}
    : line;
  return <section className={`ww-task-card ww-task-card--${task.phase}`} data-testid="authoritative-task" data-task-phase={task.phase} data-task-id={task.taskId || ''}>
    <TaskProgressLine task={task} line={progress} links={links} checkCount={summary.count} hasRisk={hasRisk}>
      {highlights.length || checks.length ? <ProgressSummary
        key={JSON.stringify([task.taskId,snapshot?.change_set?.candidate_revision_id,task.changeStatus])}
        highlights={highlights} taskId={task.taskId} checks={checks} summary={summary}/> : null}
    </TaskProgressLine>
    {designOnly && <p className="type-caption text-[var(--muted)]">
      {task.status === "succeeded" ? "未验收。仅检查了 CAD 和文件有效性，请自行核对设计要求。" : "本次未启用独立验收。"}
    </p>}
    {task.canRecover ? <p className="type-caption">{task.hasSaved && children?'仍显示上一版。':task.hasSaved?'上一个有效版本保持不变。':'本次没有保存新模型。'}{task.objective ? '原需求已保留。' : ''}{task.quota?'恢复模型服务额度后，可重试本次任务。':''}</p>:null}
    {task.phase==='candidate' && !task.waitingForSave && !children ? <p className="type-caption">审核并保存后，候选模型将成为当前版本。</p>:null}
    {task.phase==='needs_input' && !task.missingResult && !task.closedChange && !snapshot?.confirmation?.question_id ? <p className="type-caption">{task.status==='unconfirmed'?'尚未收到明确的受理结果。请查询原请求状态，系统会沿用原请求标识，避免重复建模。':'等待必要信息或计划确认，此时没有执行建模。'}</p>:null}
    {task.missingResult && onRefresh && <button className="workspace-button" onClick={onRefresh}>刷新任务状态</button>}
    {children}
    <div className="ww-task-actions">
      {task.running && onCancel && !composerHasStop ? <button className="workspace-button" type="button" disabled={!canControlTask || !task.taskId || cancelPending} onClick={onCancel}>取消任务</button>:null}
      {task.phase==='candidate' && onReview ? <button className="workspace-button workspace-button--primary" type="button" onClick={onReview} aria-label={task.waitingForSave ? "继续保存" : "审阅候选与参数变化"}>{task.waitingForSave ? "继续保存" : children ? "审阅候选模型" : "审阅候选与参数变化"}</button>:null}
      {task.canRecover && !snapshot?.recovery_question && task.recovery==='retry' && onRetry && (!needsAdmin || contact) ? <button className={needsAdmin ? "workspace-button" : "workspace-button workspace-button--primary"} type="button" disabled={!canControlTask || retrying} onClick={()=>void retry()}>{retrying?'正在确认重试请求…':needsAdmin?'服务恢复后重试':'重试本次任务'}</button>:null}
      {task.canRecover && !snapshot?.recovery_question && task.recovery!=='retry' && onRecover ? <button className="workspace-button workspace-button--primary" type="button" disabled={!canModify} onClick={()=>onRecover()}>{task.recovery==='properties'?'返回属性修正参数':task.recovery==='versions'?'返回版本重新确认':task.objective ? '修改保留的需求' : '补充建模目标'}</button>:null}
      {task.phase==='failed' && (needsAdmin || /provider|configuration|worker_unavailable|sandbox_protocol|internal_error/.test(task.errorCode || '')) ? <button className={needsAdmin ? "workspace-button workspace-button--primary" : "workspace-button"} aria-expanded={contact} type="button" onClick={()=>setContact(!contact)}>{isAdmin?'管理员处理说明':'联系管理员'}</button>:null}
    </div>
    {task.phase==='failed' && task.originalModelFailure && task.repairFailureMessage ? <div data-testid="repair-failure-chain">
      <details><summary>原始建模错误 · 自动修复未完成</summary>
        <p><strong>原始建模错误：</strong>{task.originalModelFailure.error_message}</p>
        <p><strong>修复失败原因：</strong>{task.repairFailureMessage}</p>
      </details><p className="type-caption">修复结果未通过检查，没有生成新的可审核候选。</p>
    </div>:null}
    {task.previousRequests.length > 0 && onRecover && !snapshot?.recovery_question &&
      <details className="ww-history-requests"><summary>恢复历史需求并确认</summary>
        {task.previousRequests.map(request => <button type="button" key={request} data-i18n-skip
          disabled={!canModify || retrying} onClick={() => onRecover(request)}>{request}</button>)}
      </details>}
    {task.taskId && task.phase === 'failed' && snapshot?.diagnostic_kind === 'constraint' ? <FailureDiagnostic taskId={task.taskId} canModify={canModify} onRecover={onTakeover} /> : null}
    {task.phase === "failed" && snapshot?.diagnostic_kind === 'planning' && <details><summary>查看规划拒绝原因</summary><p>{snapshot.error_message || task.errorCode}</p></details>}
    {contact ? <div className="ww-agent-confirmation"><p>{task.quota ? isAdmin ? '请核对模型服务额度与配置，恢复后重试保存的任务。' : '请将故障摘要交给项目管理员，核对模型服务额度与配置。' : '请将此任务的错误类别和故障摘要交给项目管理员，核对工作流或运行时服务。'}</p><button className="workspace-button" type="button" onClick={()=>void copy()}>{copied?'故障摘要已复制':'复制故障摘要'}</button></div>:null}
    {task.phase==='failed' ? <details className="mt-2"><summary>错误码与调用详情</summary><dl><div><dt>任务</dt><dd>{task.taskId || '尚未受理'}</dd></div><div><dt>错误码</dt><dd>{task.errorCode || '未提供'}</dd></div>
      {snapshot?.steps?.filter(step => step.error_message && step.error_message !== task.errorMessage).map(step =>
        <div key={step.id}><dt><code>{step.step_key}</code></dt><dd data-i18n-skip>{step.error_message}</dd></div>)}
      {typeof operationId === 'string' ? <div><dt>失败操作</dt><dd>{operationId}</dd></div> : null}
      {typeof action === 'string' ? <div><dt>建议动作</dt><dd>{action}</dd></div> : null}
      {typeof errorDetails.constraint_status === 'string' ? <div><dt>约束状态</dt><dd>{errorDetails.constraint_status}</dd></div> : null}
      {Object.entries(errorDetails).filter(([key]) => !['operation_id','action','constraint_status'].includes(key)).map(([key,value]) => <div key={key}><dt>{key}</dt><dd>{typeof value === 'string' ? value : JSON.stringify(value)}</dd></div>)}
      <div><dt>调用信息</dt><dd>{task.errorMessage || '无额外信息'}</dd></div></dl></details>:null}
    {error ? <p role="alert" className="type-caption text-red-700">{error}</p>:null}
  </section>;
}
