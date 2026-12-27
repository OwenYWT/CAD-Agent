import { useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { ConnectionState } from "../../hooks/useWebSocket";
import { useSessionStore } from "../../stores/sessionStore";
import type { EngineeringDomain } from "../../types/engineering";
import type { CloudDocument, SemanticFeature, SemanticParameter } from "../../types/document";
import type { ManufacturingProfile } from "../../types";
import type { RequirementBasis } from "../../types/requirements";
import { observedDocument } from "../../stores/documentHeads";
import { taskState, failurePresentation } from "../../adapters/taskState";
import { buildPromptSuggestions } from "../../utils/suggestions";
import { confirmDurableTask } from "../../services/clients/tasks";
import { EngineeringApiError } from "../../services/clients/http";
import SuggestionPills from "../SuggestionPills";
import { Icon } from "../ui/Icon";
import { AGENT_CONTEXT_LABELS } from "./agentContext";
import RequirementCard, { RequirementSummary } from "./RequirementCard";
import type { FeatureLinks } from "./TaskProgressLine";
import TaskCard from "./TaskCard";
import ChatComposer from "./ChatComposer";
import DesignAnswer from "./DesignAnswer";
import SelectionGrant from "./SelectionGrant";

interface AgentPanelProps {
  links?: FeatureLinks;
  conflict?: "loading" | "ready" | "error";
  onReadBase?: () => void;
  streamNotice?: string;
  cancelPending?: boolean;
  onReconnect?: () => void;
  onRetryView?: () => void;
  mainThread?: boolean;
  modelArtifact?: ReactNode;
  viewError?: string;
  onReviewDraft?: (note: string) => void;
  context: EngineeringDomain; connection: ConnectionState; suggestedPrompt?: string;
  onSend: (text:string,basis:RequirementBasis|undefined,upstreamId:string|undefined,acceptanceEnabled:boolean)=>boolean;
  upstream?: SemanticParameter[];
  selectionExpressions?: SemanticFeature["expressions"];
  onNewTask?:()=>void;onCancel?:()=>void;onPreview?:()=>void;onCollapse?:()=>void;embedded?:boolean;
  selectionKey?:string;selectionLabel?:string;onClearSelection?:()=>void;blockedReason?:string;
  onRetry?:(reply?:{question_id:string;answer:string})=>Promise<void>;onRecover?:(target:string,featureId?:string)=>void;onReview?:()=>void;isAdmin?:boolean;canModify?:boolean;canControlTask?:boolean;canConfirm?:boolean;
  document?:CloudDocument | null;
}

export default function AgentPanel({links,conflict,onReadBase,streamNotice,cancelPending,onReconnect,onRetryView,mainThread=false,modelArtifact,viewError,onReviewDraft,context,connection,suggestedPrompt='',onSend,onNewTask,onCancel,onPreview,onCollapse,embedded=false,selectionKey,selectionLabel,upstream=[],selectionExpressions,onClearSelection,blockedReason,onRetry,onRecover,onReview,isAdmin=false,canModify=true,canControlTask=canModify,canConfirm=canModify,document}:AgentPanelProps) {
  const panel=useSessionStore(state=>state.getActivePanel());
  const task=taskState(panel,document);
  const [input,setInput]=useState(suggestedPrompt);const [pendingRequest,setPendingRequest]=useState<string|null>(null);
  const [error,setError]=useState<string|null>(null);const [confirmationPending,setConfirmationPending]=useState(false);
  const [choice,setChoice] = useState<{taskId:string; text:string; base:string}>();
  const base = JSON.stringify([document?.document_id,document?.head_revision_id,document?.state_version,selectionKey]);
  const choosing = choice?.taskId === task.taskId && choice?.text === input && task.canRecover;
  const [reviseRequirements,setReviseRequirements]=useState(false);
  const [acceptanceEnabled,setAcceptanceEnabled]=useState(false);
  const reviewedBase=useRef<string>("");
  const reviewedTarget=useRef<string|undefined>(undefined);
  const targetKey = () => JSON.stringify([selectionKey, upstreamChoice.current?.value || ""]);
  const suggestions=useMemo(()=>buildPromptSuggestions({isEmpty:panel.messages.length===0,isGenerating:task.running,result:panel.result}),[panel.messages.length,panel.result,task.running]);
  const lastUserIndex = panel.messages.findLastIndex(message => message.role === 'user');
  const hasCurrentRequest = lastUserIndex >= 0 && panel.messages[lastUserIndex].content === task.objective;
  const thread = useRef<HTMLDivElement>(null);
  const stream = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  const upstreamChoice = useRef<HTMLSelectElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const examples = useRef<HTMLDetailsElement>(null);
  const history = useMemo(() => {
    const seen = new Set<string>();
    return panel.messages.flatMap((message, index) => {
      const result = message.result;
      const id = result?.workflow_run_id;
      const failed = result?.success === false && !result.needs_confirmation && result.task_status !== "cancelled";
      if (result && result === panel.submissionFailure && !pendingRequest) return [];
      if (id) {
        const key = JSON.stringify([id, failed ? "failed" : message.content]);
        if (seen.has(key) || (id === task.taskId && !pendingRequest && result.task_status !== 'waiting_confirmation'
          && (failed || message.content === 'CAD 模型已生成' || message.content === '任务已取消'))) return [];
        seen.add(key);
      }
      const summary = failed ? result.submission_outcome === "rejected" ? "请求未被受理"
        : result.task_status === "timed_out" ? "任务执行超时"
        : failurePresentation(result.error?.type || "", result.error?.message).title : message.content;
      return [{message, index, summary}];
    });
  }, [panel.messages, panel.submissionFailure, task.taskId, pendingRequest]);
  useLayoutEffect(() => {
    const viewport = thread.current, content = stream.current;
    if (!viewport || !content) return;
    const stick = () => {
      if (!followLatest.current) return;
      // A tall previous model can otherwise push the reason for stopping
      // above the viewport on entry, leaving only the old model and controls.
      const stopped = content.querySelector(".ww-task-card--failed, .ww-task-card--cancelled");
      viewport.scrollTop = stopped
        ? viewport.scrollTop + stopped.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 12
        : viewport.scrollHeight;
    };
    stick();
    const observer = new ResizeObserver(stick);
    observer.observe(content);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, []);
  const contextValue=task.snapshot?.request_payload.operation_context;
  const profile=task.snapshot?.request_payload.manufacturing_profile as ManufacturingProfile|null|undefined;
  const recover = (historyRequest?:string) => {
    if (task.recovery === 'properties' || task.recovery === 'versions') {
      onRecover?.(task.recovery);
      return;
    }
    reviewedBase.current = base;
    reviewedTarget.current = targetKey();
    setError(null);
    if (historyRequest) {
      setReviseRequirements(true);
      setPendingRequest(historyRequest);
    } else {
      setInput(task.objective);
      composer.current?.focus();
    }
  };
  const confirmation = task.status === 'waiting_confirmation' ? panel.durable?.confirmation : null;
  const [sentDecision,setSentDecision] = useState<string>();
  const planKey = confirmation?.plan_hash && confirmation.workflow_run_id + confirmation.plan_hash;
  const decided = Boolean(planKey && sentDecision === planKey);
  const draftSelection = !task.running && task.status !== 'waiting_confirmation';
  const recovery = conflict || confirmation ? undefined : task.snapshot?.recovery_question;
  const question = confirmation?.question_id || recovery?.question_id;
  const answering = !!question;
  const restoring = (task.status === 'waiting_confirmation' && !confirmation) ||
    (!!task.taskId && !task.snapshot && ['failed','timed_out'].includes(task.status || ''));
  const [draftFor,setDraftFor] = useState<string>();
  const staleDraft = !!input.trim() && draftFor !== undefined && draftFor !== question;
  const mayAnswer = recovery ? canControlTask && !!onRetry : canConfirm;
  const reviewRequest=(withBasis=false)=>{
    if(!input.trim() || task.running || pendingRequest || restoring || staleDraft)return;
    followLatest.current = true;
    if (answering) {
      if (mayAnswer) void submitServerConfirmation(true,input.trim());
      return;
    }
    if (task.phase === 'candidate' && onReviewDraft) { onReviewDraft(input.trim()); return; }
    if(blockedReason){setError(blockedReason);return;}
    reviewedBase.current = base;
    reviewedTarget.current=targetKey();
    if (task.canRecover && task.taskId && !withBasis) {
      // Never infer a retry from the user’s words. Keep the draft until they
      // choose an immutable retry or a new request against the displayed head.
      setChoice({taskId:task.taskId,text:input,base});setError(null);return;
    }
    if (withBasis) {setPendingRequest(input.trim());setReviseRequirements(true);setError(null);return;}
    execute(undefined,input.trim());
  };
  const execute=(basis?:RequirementBasis, objective=pendingRequest)=>{
    if(!objective)return;
    if (reviewedBase.current !== base || reviewedTarget.current !== targetKey()) {
      setPendingRequest(null);setChoice(undefined);setError("当前版本或选区已改变，请重新核对后发送。");return;
    }
    if (document) {
      const latest = observedDocument(document.document_id);
      if (!latest || latest.head_revision_id !== document.head_revision_id || latest.state_version !== document.state_version ||
          (conflict && conflict !== "ready")) {
        setPendingRequest(null);setChoice(undefined);setError("当前版本或选区已改变，请重新核对后发送。");return;
      }
    }
    if(blockedReason){setError(blockedReason);return;}
    const confirmedRequest = basis?.target || objective;
    if (!onSend(confirmedRequest,basis,upstreamChoice.current?.value || undefined,acceptanceEnabled)) {
      setError(connection === "connected" ? "需求已保留，请核对当前任务状态。" : "实时连接尚未就绪，需求已保留。");
      return;
    }
    if (upstreamChoice.current) upstreamChoice.current.value = "";
    setAcceptanceEnabled(false);
    useSessionStore.getState().beginGeneration(undefined,basis);useSessionStore.getState().addMessage({role:'user',content:confirmedRequest});
    setChoice(undefined);setInput('');setPendingRequest(null);setError(null);
  };
  const submitServerConfirmation=async(accepted:boolean, answer="")=>{
    if (confirmationPending || decided || (!confirmation && !recovery)) return;
    setConfirmationPending(true);setError(null);
    try {
      if (recovery && onRetry) await onRetry({question_id:recovery.question_id,answer});
      else if (confirmation) await confirmDurableTask(confirmation.workflow_run_id,accepted,
        accepted?answer:'用户拒绝当前执行计划',confirmation.question_id,confirmation.plan_hash);
      if (planKey) {
        setSentDecision(planKey);
        if (!accepted && confirmation?.selection_context) onClearSelection?.();
      }
      if (answer) setInput(current=>current.trim()===answer?'':current);
    }
    catch(cause){setError(cause instanceof EngineeringApiError && cause.code==='confirmation_not_waiting'?'任务状态已变化，正在等待最新状态。':cause instanceof Error?cause.message:'任务确认失败');}
    finally{setConfirmationPending(false);}
  };
  return <section className={`ww-agent-panel ${embedded?'ww-agent-panel--embedded':''}`}>
    {embedded && !mainThread?<header className="ww-pane-header"><div className="ww-agent-title"><Icon name="message" size={16}/><h2>Agent</h2></div>
      {onCollapse?<button aria-label="折叠 Agent" className="workspace-icon-button" onClick={onCollapse} type="button"><Icon name="minus" size={15}/></button>:null}</header>:null}
    <div className="ww-agent-thread" ref={thread} onScroll={event => {
      const node = event.currentTarget;
      followLatest.current = node.scrollHeight - node.clientHeight - node.scrollTop < 72;
    }}>
      <div className="ww-chat-stream" ref={stream} onClickCapture={event => {
        if (event.target instanceof Element && event.target.closest('summary')) followLatest.current = false;
      }}>
      {context !== 'mechanical' ? <p className="type-caption text-[var(--muted)]">{AGENT_CONTEXT_LABELS[context]}</p> : null}
      {connection !== 'connected' ? <p role="status" className="type-caption text-amber-800">{connection === 'disconnected' ? '实时连接已断开' : '实时连接中'}</p> : null}
      {history.map(({message, index, summary}) => index === lastUserIndex && hasCurrentRequest
        ? <RequirementSummary key={index} compact objective={task.objective} basis={contextValue?.requirement_basis || panel.requirementBasis} profile={profile}/>
        : message.role === 'user'
          ? <div key={index} className="ww-request-message" aria-label="用户需求"><p data-i18n-skip>{message.content}</p></div>
          : <article key={index} className="ww-chat-reply" aria-label="CAD-Agent"><p data-i18n-skip={message.result ? undefined : true}>{summary}</p>
              {message.result && (message.result.workflow_run_id || message.result.error) ? <details><summary>任务详情</summary>
                {message.result.needs_confirmation ? <span>此前待确认 </span> : message.result.success === false && message.result.task_status !== 'cancelled' ? <span>上次失败 </span> : null}
                <code>{message.result.workflow_run_id}</code>
                {message.result.error && message.result.task_status !== "cancelled" && <p data-i18n-skip>{message.result.error.message}</p>}</details> : null}</article>)}
      {task.objective && !hasCurrentRequest ? <RequirementSummary compact objective={task.objective} basis={contextValue?.requirement_basis || panel.requirementBasis} profile={profile}/> : null}
      {!pendingRequest ? <TaskCard key={task.taskId || 'submitting'} task={task} currentStep={panel.currentStep} stepHistory={panel.stepHistory} links={links}
        cancelPending={cancelPending} pendingText={cancelPending ? "正在取消任务" : streamNotice} onRefresh={onReconnect} onRetry={choosing && !task.quota && !task.configuration ? undefined : onRetry} onRecover={recover} onTakeover={id=>onRecover?.("properties",id)} onCancel={onCancel} composerHasStop={mainThread} onReview={onReview} isAdmin={isAdmin} canModify={canModify} canControlTask={canControlTask}>{modelArtifact}</TaskCard> : modelArtifact}
      {(streamNotice || connection === 'disconnected') && onReconnect && <div className="type-caption">
        {streamNotice && (!task.running || !mainThread || cancelPending || task.status==='cancelling') && <span role="status">{streamNotice} </span>}
        <button type="button" className="workspace-button" onClick={onReconnect}>重新连接</button></div>}
      {viewError ? <p role="alert" className="ww-agent-error">{viewError} <button onClick={onRetryView}>重新加载版本</button></p> : null}
      {conflict && !pendingRequest && <div className="ww-agent-confirmation" role="status">
        {conflict === "loading" ? "正在核对原任务与当前版本…" : conflict === "error" || !document ?
          <>当前版本读取失败。 <button className="workspace-button" type="button" onClick={onReadBase}>重新读取当前版本</button></>
          : <>
            <strong>原版本或重试标识已变化</strong>
            <p>原基线 {task.snapshot?.request_payload.expected_base_revision_id?.slice(0,8) || "未知"} · 当前版本 {document.head_revision_id.slice(0,8)} · 修订计数 {document.state_version}</p>
            <p>请按当前版本重新核对修改范围。新需求不会自动沿用原任务的选区和草稿。</p>
            <button className="workspace-button" type="button" disabled={!canModify || !!blockedReason} onClick={()=>recover(task.objective)}>核对原需求</button>
          </>}
      </div>}
      {pendingRequest ? <div className="ww-request-message" aria-label="待确认的需求"><p data-i18n-skip>{pendingRequest}</p></div> : null}
      {pendingRequest && (!task.hasSaved || reviseRequirements) ? <RequirementCard key={pendingRequest} objectiveInThread objective={pendingRequest} profile={profile} initialBasis={reviseRequirements ? contextValue?.requirement_basis || panel.requirementBasis || undefined : undefined} onBack={()=>{setPendingRequest(null);setReviseRequirements(false);}} onConfirm={basis=>execute(basis)} disabled={task.running || !canModify}/>:null}
      {pendingRequest && task.hasSaved && !reviseRequirements ? <div className="ww-agent-confirmation" data-task-phase="needs_input"><p>确认本次修改</p><p>目标：{selectionLabel || '当前已保存版本'}。修改明确尺寸或依据时，请先重新确认需求；原版本记录保留。</p><div className="mt-3 flex flex-wrap gap-2"><button className="workspace-button" onClick={()=>setPendingRequest(null)} type="button">返回修改</button><button className="workspace-button" onClick={()=>setReviseRequirements(true)} type="button">修改需求尺寸或依据</button><button className="workspace-button workspace-button--primary" onClick={()=>execute()} type="button">确认并执行</button></div></div>:null}
      {recovery && onRetry && !pendingRequest && <DesignAnswer key={recovery.question_id}
        question={recovery.question} references={recovery.part_references} disabled={confirmationPending || !canControlTask}
        onAnswer={answer=>void submitServerConfirmation(true,answer)}/>}
      {task.status==='waiting_confirmation' && panel.durable?.confirmation?.question_id ?
        <DesignAnswer key={panel.durable.confirmation.question_id} question={panel.durable.confirmation.reason}
          references={panel.durable.confirmation.part_references}
          disabled={confirmationPending || !canConfirm} onAnswer={answer=>void submitServerConfirmation(true,answer)}/>
        : confirmation?.plan_hash ? <div className="ww-agent-confirmation ww-agent-confirmation--server" role="group" aria-label="服务端执行计划确认">
          <p>执行计划等待确认</p>
          <dl>
            <div><dt>需要确认</dt><dd>{confirmation.reason}</dd></div>
            <div><dt>影响对象</dt><dd>{confirmation.affected_objects.map(item => item.label).join('、')}</dd></div>
          </dl>
          <SelectionGrant selection={confirmation.selection_context} />
          <details><summary>计划身份</summary><code>{confirmation.plan_hash}</code></details>
          {decided ? <p role="status">已发送确认，等待任务更新</p> :
            <div className="mt-3 flex flex-wrap gap-2">
              <button className="workspace-button" disabled={confirmationPending || !canConfirm} onClick={()=>void submitServerConfirmation(false)} type="button">
                {confirmation.selection_context ? "撤回授权并拒绝计划" : "拒绝"}
              </button>
              <button className="workspace-button workspace-button--primary" disabled={confirmationPending || !canConfirm} onClick={()=>void submitServerConfirmation(true)} type="button">{confirmationPending?'提交中…':'确认并继续'}</button>
            </div>}
        </div> : null}
      {!modelArtifact && (task.phase==='candidate' || task.phase==='saved') && panel.result?.success && onPreview?<button className="workspace-button my-2" onClick={onPreview} type="button"><Icon name="box" size={14}/>查看{task.phase==='candidate'?'候选模型':'已保存模型'}</button>:null}
      {error?<p className="ww-agent-error" role="alert">{error}</p>:null}
      </div>
    </div>
    <footer className="ww-chat-dock">
      {draftSelection && selectionLabel ? <div className="ww-chat-selection" data-testid="agent-selection">已选中：<span data-i18n-skip>{selectionLabel}</span>
        {onClearSelection ? <button type="button" onClick={onClearSelection}>清除本次 AI 选择</button> : null}</div> : null}
      {draftSelection && selectionLabel && upstream.length > 0 && canModify && !answering && !onReviewDraft ?
        <div className="ww-chat-notice ww-grant">
          <label>本次可额外修改的上游参数
          <select key={base} ref={upstreamChoice} defaultValue="" className="block max-w-full">
            <option value="">仅限选区</option>
            {upstream.map(p => <option key={p.id} value={p.id} data-i18n-skip>{p.id} · {p.value} {p.unit}</option>)}
          </select></label>
          <p>列出上游对象的可编辑参数。修改共享参数会影响引用它的其他特征。</p>
          {!!selectionExpressions?.length && <details className="max-h-28 overflow-auto">
            <summary>选区的驱动表达式</summary>
            {selectionExpressions.map(row => <code key={row.property} className="block break-all" data-i18n-skip>
              {row.property} = {row.expression}
            </code>)}
          </details>}
        </div> : null}
      {blockedReason && !onReviewDraft ? <p role="status" className="ww-chat-notice">{blockedReason}</p> : null}
      {question && !pendingRequest && <div className="ww-chat-notice">
        正在回答：{recovery?.question || confirmation?.reason}
        {onNewTask && canModify && <button type="button" className="workspace-button"
          onClick={onNewTask}>另开任务</button>}</div>}
      {staleDraft && <p role="status">原问题已变化，请核对并编辑补充内容。</p>}
      {choosing && choice && !pendingRequest && !answering && <div className="ww-recovery-choice" role="group" aria-label="确认本次操作">
        <p>原任务未完成。新需求将使用输入框中的内容。{task.hasSaved && document && <> 当前版本 <span data-i18n-skip>{document.head_revision_id.slice(0,8)}</span></>}</p>
        {task.recovery === "retry" && onRetry && !task.quota && !task.configuration ?
          <button className="workspace-button" type="button" disabled={!canModify || !!blockedReason || confirmationPending}
            onClick={async () => {
              setConfirmationPending(true);
              try { await onRetry(); setInput(value=>value===choice.text?"":value); setChoice(undefined); }
              catch (cause) { setError(cause instanceof Error ? cause.message : "重试提交失败"); }
              finally { setConfirmationPending(false); }
            }}>重试原任务</button> :
          (task.recovery === "properties" || task.recovery === "versions") && <button className="workspace-button" type="button" onClick={()=>recover()}>
            {task.recovery === "properties" ? "回到属性" : "回到版本"}</button>}
        <button className="workspace-button workspace-button--primary" type="button" disabled={!canModify || connection !== "connected" || !!blockedReason || confirmationPending || !!conflict && conflict !== "ready"}
          onClick={()=>{
            if (choice.base !== base) {setChoice(undefined);setError("当前版本或选区已改变，请重新核对后发送。");return;}
            execute(undefined,input.trim());
          }}>发送新需求</button>
        <button type="button" className="workspace-button" onClick={()=>{setChoice(undefined);composer.current?.focus();}}>返回编辑</button>
      </div>}
      <ChatComposer inputRef={composer} label="询问 Agent" submitLabel={answering?"提交补充":"发送需求"} value={input} onChange={value=>{setChoice(undefined);setDraftFor(question);setInput(value);}} onSubmit={()=>reviewRequest()}
        acceptance={canModify && !answering && !task.running && !onReviewDraft && !pendingRequest
          ? {enabled: acceptanceEnabled, onChange: setAcceptanceEnabled} : undefined}
        placeholder={answering ? "补充当前设计问题…" : pendingRequest ? "请先确认上方的建模条件" : onReviewDraft ? "描述你希望怎样修改这个候选模型…" : "继续描述你的设计…"}
        disabled={answering ? !mayAnswer || confirmationPending : !!pendingRequest || (!canModify && !onReviewDraft)}
        sendDisabled={restoring || staleDraft || choosing || (answering ? !mayAnswer || confirmationPending : task.running || (!onReviewDraft && (!!blockedReason || connection !== "connected")))}
        onStop={task.running && mainThread ? onCancel : undefined}
        stopDisabled={cancelPending || !canControlTask || !task.taskId}
        tools={canModify && !pendingRequest && !answering ? <>
          {input.trim() && !task.running && !onReviewDraft && <button className="ww-chat-tool" type="button" title="补充设计依据" aria-label="补充设计依据"
            onClick={()=>reviewRequest(true)}><Icon name="compose" size={18}/></button>}
          {suggestions.length > 0 && <details className="ww-chat-suggestions" ref={examples}
          onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}
          onKeyDown={event => {
            if (event.key !== "Escape" || !event.currentTarget.open) return;
            event.preventDefault();
            event.currentTarget.open = false;
            event.currentTarget.querySelector("summary")?.focus();
          }}>
          <summary aria-label="需求示例" title="需求示例"><Icon name="plus" size={19}/></summary>
          <div><SuggestionPills onSelect={suggestion => {
            setInput(suggestion.prompt);
            if (examples.current) examples.current.open = false;
            composer.current?.focus();
          }} suggestions={suggestions}/></div>
        </details>}</> : null} />
    </footer>
  </section>;
}
