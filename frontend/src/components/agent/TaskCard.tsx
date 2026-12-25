import { useState, type ReactNode } from "react";
import TaskProgressLine, {type FeatureLinks} from "./TaskProgressLine";
import {progressLabels, taskProgress, type ProgressItem, type ProgressRecord, type ProgressSource} from "../../adapters/taskProgress";
import type { taskState } from "../../adapters/taskState";
import { engineeringTaskEventLabel } from "../../utils/engineeringLabels";
import { getTaskValidationEvidence, type TaskValidationEvidence } from "../../services/clients/tasks";
import { engineeringMeasurements, engineeringSourceContext, engineeringVerificationNotices } from "../../adapters/engineeringMeasurements";
import FailureDiagnostic from "./FailureDiagnostic";

const STATUS:Record<string,string>={pending:'等待执行',ready:'等待执行',queued:'等待执行',running:'正在执行',succeeded:'已完成',success:'已完成',failed:'失败',cancelled:'已取消',timed_out:'超时',skipped:'未执行'};
const GATES: Record<string,string> = {geometry:'几何检查',visual:'外观检查',dfm:'制造条件检查',artifact_integrity:'文件完整性',bom:'物料清单检查'};

function ValidationEvidenceDetails({taskId,evidenceId}:{taskId:string;evidenceId:string}) {
  const [evidence,setEvidence]=useState<TaskValidationEvidence | null>(null);
  const [error,setError]=useState('');
  const [pending,setPending]=useState(false);
  const sourceContext = evidence ? engineeringSourceContext(evidence.report) : null;
  const load=async()=>{
    if(pending)return;
    setPending(true);setError('');
    try{setEvidence(await getTaskValidationEvidence(taskId,evidenceId));}
    catch(cause){setError(cause instanceof Error ? cause.message : '检查证据读取失败');}
    finally{setPending(false);}
  };
  return <div>
    {!evidence ? <button className="workspace-button" type="button" disabled={pending} onClick={()=>void load()}>{pending?'正在核对检查证据…':'查看检查对象、版本与规则'}</button> : <div data-testid="validation-evidence">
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
    </div>}
    {error?<p role="alert">{error}</p>:null}
  </div>;
}

type Task = ReturnType<typeof taskState>;

function ProgressEntry({row, task, line}: {row: ProgressRecord; task: Task; line: ProgressItem}) {
  const {check, plan, step, event, update} = row;
  if (check && task.taskId) {
    return <li data-outcome={check.outcome}>
      <div className="ww-step-title">
        <span>{GATES[check.gate] || check.gate}</span>
        <span>{check.outcome === "passed" ? "通过" : check.outcome === "failed" ? "未通过" : "未验证"}</span>
      </div>
      <p className="ww-step-info">{check.mode === "required" ? "必需检查" : "参考检查"}
        {check.issues.length > 0 && <span data-i18n-skip> · {check.issues.join('；')}</span>}
      </p>
      <ValidationEvidenceDetails key={JSON.stringify([task.taskId,check.evidence_id,task.snapshot?.change_set?.candidate_revision_id])} taskId={task.taskId} evidenceId={check.evidence_id}/>
    </li>;
  }
  const kind = step?.kind || String(update?.detail?.step_kind || "");
  const key = step?.step_key || plan?.key || update?.detail?.step_key;
  const current = event?.sequence === line.sequence;
  if (!step && !plan && (!key || !kind)) {
    return !current && event ? <li data-outcome={update?.status}>{event.text}</li> : null;
  }
  const label = progressLabels[kind]?.name || engineeringTaskEventLabel(kind);
  const description = current && line.description ? undefined : plan?.description;
  const status = row.status;
  const stopped = task.canRecover && status && ["pending","ready","queued","running"].includes(status);
  const attempts = Math.max(step?.attempt_count ?? 0, update?.attempt ?? 0);
  return <li data-outcome={stopped ? "cancelled" : status} data-step-key={typeof key === "string" ? key : undefined}>
    <div className="ww-step-title">
      {description ? <span data-i18n-skip>{description}</span> : <span>{kind && label !== kind ? label : "建模步骤"}</span>}
      <span className="ww-step-state">{stopped ? "已停止" : status ? STATUS[status] || "尚未完成" : "计划"}</span>
      {typeof key === "string" && <code className="ww-step-key"><span className="sr-only">操作标识：</span>{key}</code>}
    </div>
    {attempts || plan?.kind || plan?.objects.length ? <div className="ww-step-info">
      {attempts > 0 && <span>执行尝试：{attempts}</span>}
      {plan?.kind && <span>操作 <code>{plan.kind}</code></span>}
      {plan?.objects.length ? <span>影响对象 <span data-i18n-skip>{plan.objects.join("、")}</span></span> : null}
    </div> : null}
    {step?.error_message && <p data-i18n-skip>{step.error_message}</p>}
  </li>;
}

function ExecutionRecord({task, records, line}: {task: Task; records: ProgressRecord[]; line: ProgressItem}) {
  return <div className="ww-progress-body">
    <ol className="ww-progress-steps" aria-label="执行记录">
      {records.map(row => <ProgressEntry key={row.id} row={row} task={task} line={line}/>)}
    </ol>
    <dl className="ww-run-meta">
      <div><dt className="sr-only">操作</dt><dd>{task.operationLabel}</dd></div>
      <div><dt className="sr-only">任务状态</dt><dd>{task.label}</dd></div>
      {task.taskId && <div><dt>任务编号</dt><dd><code>{task.taskId}</code></dd></div>}
    </dl>
  </div>;
}

export default function TaskCard({task,currentStep,stepHistory,links,pendingText,cancelPending,onRefresh,onRetry,onRecover,onTakeover,onCancel,onReview,children,composerHasStop=false,isAdmin=false,canModify=true,canControlTask=canModify}:ProgressSource & {
  canControlTask?:boolean; cancelPending?:boolean; links?:FeatureLinks; pendingText?:string; onRefresh?:()=>void;
  task:ReturnType<typeof taskState>;onRetry?:()=>Promise<void>;onRecover?:(request?:string)=>void;onTakeover?:(featureId?:string)=>void;onCancel?:()=>void;onReview?:()=>void;isAdmin?:boolean;canModify?:boolean;composerHasStop?:boolean;children?:ReactNode;
}) {
  const [retrying,setRetrying]=useState(false);const [error,setError]=useState('');const [contact,setContact]=useState(false);const [copied,setCopied]=useState(false);
  const retry=async()=>{if(!onRetry || retrying)return;setRetrying(true);setError('');try{await onRetry();}catch(e){setError(e instanceof Error?e.message:'重试提交失败');}finally{setRetrying(false);}};
  const snapshot=task.snapshot;
  const errorDetails = task.error?.details || {};
  const operationId = task.error && 'operation_id' in task.error ? task.error.operation_id : errorDetails.operation_id;
  const action = task.error && 'action' in task.error ? task.error.action : errorDetails.action;
  const copy=async()=>{try{await navigator.clipboard.writeText(`CAD 任务故障\n任务：${task.taskId}\n需求：${task.objective}\n错误：${task.errorCode}\n${task.errorMessage}`);setCopied(true);}catch{setError('无法访问剪贴板，请展开错误详情后手动复制。');}};
  const needsAdmin = task.quota || task.configuration;
  const {line, records} = taskProgress(task,currentStep,stepHistory);
  const risks = snapshot?.agent?.risk_summary?.issue_count;
  const checks = new Map(snapshot?.agent?.validations?.map(check => [check.gate,check]));
  const hasRisk = (typeof risks === "number" && risks > 0)
    || [...checks.values()].some(check => ["failed","indeterminate"].includes(check.outcome));
  const progress = pendingText && task.running && task.status!=="submitting" && task.status!=="cancelling"
    ? {text:pendingText,sequence:0,animate:false}
    : line;
  return <section className={`ww-task-card ww-task-card--${task.phase}`} data-testid="authoritative-task" data-task-phase={task.phase} data-task-id={task.taskId || ''}>
    <TaskProgressLine task={task} line={progress} links={links} hasRisk={hasRisk}>
      {task.taskId || snapshot?.steps?.length || records.length
        ? <ExecutionRecord task={task} records={records} line={progress}/> : null}
    </TaskProgressLine>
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
      {typeof operationId === 'string' ? <div><dt>失败操作</dt><dd>{operationId}</dd></div> : null}
      {typeof action === 'string' ? <div><dt>建议动作</dt><dd>{action}</dd></div> : null}
      {typeof errorDetails.constraint_status === 'string' ? <div><dt>约束状态</dt><dd>{errorDetails.constraint_status}</dd></div> : null}
      {Object.entries(errorDetails).filter(([key]) => !['operation_id','action','constraint_status'].includes(key)).map(([key,value]) => <div key={key}><dt>{key}</dt><dd>{typeof value === 'string' ? value : JSON.stringify(value)}</dd></div>)}
      <div><dt>调用信息</dt><dd>{task.errorMessage || '无额外信息'}</dd></div></dl></details>:null}
    {error ? <p role="alert" className="type-caption text-red-700">{error}</p>:null}
  </section>;
}
