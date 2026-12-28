import assert from "node:assert/strict";
import test from "node:test";
import { useSessionStore } from "../src/stores/sessionStore.ts";
import type { ChatMessage, DurableTaskSnapshot } from "../src/types/index.ts";
import { taskHistory, taskState } from "../src/adapters/taskState.ts";

function panel() { useSessionStore.getState().reset(); return useSessionStore.getState().getActivePanel(); }
function snapshot(id: string, status: string): DurableTaskSnapshot {
  return { id, project_id: 'project', kind: 'mcad.agent_v2', status,
    request_payload: {branch_id:'branch',objective:'制作手机壳'}, last_event_sequence:8,
    error_code:status==='failed'?'ProviderQuotaError':null, error_message:status==='failed'?'模型服务额度不足':null };
}

test('task and provider budgets remain distinct from provider account quota and missing input', () => {
  for (const code of ['provider_budget_exhausted','agent_work_budget_exhausted','agent_tool_budget_exhausted']) {
    const p=panel(); const s=useSessionStore.getState();
    s.applyDurableSnapshot({...snapshot(code,'failed'),error_code:code,error_message:'已达到冻结的任务预算'},p.id);
    const state=taskState(s.getActivePanel());
    assert.equal(state.phase,'failed'); assert.equal(state.title,'本次任务预算已耗尽');
    assert.equal(state.quota,false); assert.equal(state.repairFailureMessage,'已达到冻结的任务预算');
  }
});

test('terminal repair budget reason takes precedence over the last native failure', () => {
  const p=panel(); const s=useSessionStore.getState();
  const stopped='当前失败操作 screw；已通过 throat、clamp；整体修复预算已耗尽（2/2）';
  s.applyDurableSnapshot({...snapshot('cuts','failed'), error_code:'agent_freecad_repair_budget_exhausted',
    error_message:stopped,steps:[
      {id:'original',step_key:'model',kind:'agent_freecad_operations',status:'failed',attempt_count:1,
        error_code:'subtractive_feature_no_effect',error_message:'throat removed no material'},
      {id:'last',step_key:'repair-model-02',kind:'agent_freecad_repair',status:'failed',attempt_count:1,
        error_code:'subtractive_feature_no_effect',error_message:'screw removed no material'}]},p.id);
  const state=taskState(s.getActivePanel());
  assert.equal(state.originalModelFailure?.error_message,'throat removed no material');
  assert.equal(state.repairFailureMessage,stopped);
});

test('failed repair preserves the original modeling error on the same task', () => {
  const p=panel(); const s=useSessionStore.getState();
  s.applyDurableSnapshot({...snapshot('constraint-task','failed'), error_code:'constraint_patch_rejected',
    error_message:'patch would lose required connectivity',steps:[
      {id:'original',step_key:'model',kind:'agent_freecad_operations',status:'failed',attempt_count:1,
        error_code:'sketch_redundant_constraints',error_message:'Profile contains redundant constraints'},
      {id:'repair',step_key:'repair-model',kind:'agent_freecad_repair',status:'failed',attempt_count:1,
        error_code:'constraint_patch_rejected',error_message:'patch would lose required connectivity'}]},p.id);
  const state=taskState(s.getActivePanel());
  assert.equal(state.originalModelFailure?.error_message,'Profile contains redundant constraints');
  assert.equal(state.repairFailureMessage,'patch would lose required connectivity');
  s.beginGeneration();
  s.setDurableWorkflowStarted({workflow_run_id:'retry-task',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'pending'});
  s.applyDurableSnapshot(snapshot('retry-task','running'),p.id);
  assert.equal(taskState(s.getActivePanel()).originalModelFailure,null);
  assert.equal(taskState(s.getActivePanel()).repairFailureMessage,'');
});

test('recovery preserves the exact task and offers only current-panel user messages for manual selection', () => {
  const p=panel(), s=useSessionStore.getState();
  s.addMessage({role:'user',content:'创建底板'});
  s.addMessage({role:'assistant',content:'助手建议不能作为原始需求'});
  s.addMessage({role:'user',content:'继续'});
  s.applyDurableSnapshot({...snapshot('legacy','failed'),kind:'mcad.agent.v2.generate',
    request_payload:{objective:'把孔径改为 4 mm'}},p.id);
  const current=taskState(s.getActivePanel());
  assert.equal(current.objective,'把孔径改为 4 mm');
  assert.deepEqual(current.previousRequests,['继续','创建底板']);
});

test('missing history never invents the objective for a continuation', () => {
  const p=panel(), s=useSessionStore.getState();
  s.addMessage({role:'assistant',content:'生成手机壳'});
  s.applyDurableSnapshot({...snapshot('legacy','failed'),kind:'mcad.agent.v2.generate',
    request_payload:{objective:'继续'}},p.id);
  const current=taskState(s.getActivePanel());
  assert.equal(current.objective,'继续');
  assert.deepEqual(current.previousRequests,[]);
});

test('free text does not change task identity, recovery action or restore old requirements', () => {
  for (const objective of ['继续',' 重试！ ','continue.', '再试一次','继续增加两个孔','将文字改为“继续”']) {
    const p=panel(), s=useSessionStore.getState();
    s.addMessage({role:'assistant',content:'生成手机壳'});
    s.applyDurableSnapshot({...snapshot('task','failed'),kind:'mcad.agent.v2.generate',request_payload:{objective}},p.id);
    const current=taskState(s.getActivePanel());
    assert.equal(current.objective,objective);
    assert.equal(current.recovery,'retry');
    assert.deepEqual(current.previousRequests,[]);
  }
});

test('terminal snapshot cannot be restarted by replayed running steps', () => {
  const p=panel();const s=useSessionStore.getState();s.applyDurableSnapshot(snapshot('task-1','failed'),p.id);
  s.setStep({step:'planning',message:'需求与方案进行中',status:'running',detail:{source:'durable_task_event',sequence:2,workflow_run_id:'task-1'}},p.id);
  assert.equal(s.getActivePanel().isGenerating,false);
  assert.equal(s.getActivePanel().currentStep,null);
});

test('waiting for confirmation has no execution spinner', () => {
  const p=panel();const s=useSessionStore.getState();s.applyDurableSnapshot(snapshot('task-1','waiting_confirmation'),p.id);
  assert.equal(s.getActivePanel().isGenerating,false);
});

test('historical restore reports a document operation conflict instead of waiting forever', () => {
  const p=panel();const s=useSessionStore.getState();
  s.applyDurableSnapshot({...snapshot('restore-task','failed'), kind:'mcad.agent.v2.modify',
    request_payload:{...snapshot('restore-task','failed').request_payload, revision_restore:{source_revision_id:'history'}} ,
    error_code:'document_operation_in_progress',
    error_message:'文档已有任务进行中'},p.id);
  const state=taskState(s.getActivePanel());
  assert.equal(state.phase,'failed');
  assert.equal(state.running,false);
  assert.equal(state.title,'文档已有任务进行中');
  assert.equal(state.errorCode,'document_operation_in_progress');
});

test('old workflow snapshot and events cannot overwrite a new retry', () => {
  const p=panel();const s=useSessionStore.getState();s.applyDurableSnapshot(snapshot('task-1','failed'),p.id);
  s.beginGeneration();s.setDurableWorkflowStarted({workflow_run_id:'task-2',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'pending'});
  s.applyDurableSnapshot(snapshot('task-1','failed'),p.id);
  s.applyDurableEvent({id:'old',workflow_run_id:'task-1',sequence:50,event_type:'workflow.failed',payload:{},occurred_at:new Date().toISOString()},p.id);
  assert.equal(s.getActivePanel().durable?.workflowRunId,'task-2');
  assert.equal(s.getActivePanel().lastError,null);
  assert.equal(s.getActivePanel().isGenerating,true);
});

test('failed modification keeps the last valid model and clears current activity', () => {
  const p=panel();const s=useSessionStore.getState();s.setResult({success:true,workflow_run_id:'good',files:{fcstd:'/api/files/good/model.FCStd'},code:'native'},p.id);
  s.beginGeneration();s.setDurableWorkflowStarted({workflow_run_id:'bad',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'pending'});
  s.applyDurableSnapshot(snapshot('bad','failed'),p.id);
  assert.equal(s.getActivePanel().result?.files?.fcstd,'/api/files/good/model.FCStd');
  assert.equal(s.getActivePanel().currentStep,null);
});

test('accepted retries replace only their own previous attempts in the visible chat', () => {
  const p = panel(), s = useSessionStore.getState();
  const request = {role: 'user' as const, content: '制作手机壳'};
  const start = (id: string, retryOf?: string) => {
    s.beginGeneration();
    s.setDurableWorkflowStarted({workflow_run_id:id, project_id:'project', branch_id:'branch',
      expected_base_revision_id:'base', panel_id:p.id, status:'pending', retry_of_workflow_run_id:retryOf});
  };
  const visible = () => {
    const current = s.getActivePanel();
    return taskHistory(current, taskState(current).taskId, false)
      .map(({message}) => message.result?.workflow_run_id ?? message.content);
  };
  s.addMessage(request);
  s.applyDurableSnapshot(snapshot('unrelated','failed'),p.id);
  s.addMessage(request);
  start('first');
  s.applyDurableSnapshot(snapshot('first','timed_out'),p.id);
  const prior = [request.content,'unrelated',request.content];
  assert.deepEqual(visible(),prior);
  start('second','first');
  assert.deepEqual(visible(),prior);
  assert.equal(taskState(s.getActivePanel()).retrying,true);
  s.applyDurableSnapshot(snapshot('second','running'),p.id,true);
  s.applyDurableSnapshot(snapshot('first','timed_out'),p.id);
  assert.deepEqual(visible(),prior);
  s.applyDurableSnapshot(snapshot('second','failed'),p.id);
  assert.equal(taskState(s.getActivePanel()).retrying,false);
  assert.deepEqual(visible(),prior);
  start('third','second');
  s.applyDurableSnapshot(snapshot('third','cancelled'),p.id);
  assert.deepEqual(visible(),prior);
  start('last','third');
  s.applyDurableSnapshot(snapshot('last','succeeded'),p.id);
  assert.deepEqual(visible(),prior);
  assert.deepEqual(s.getActivePanel().messages.flatMap(m => m.result ? [m.result.workflow_run_id] : []),
    ['unrelated','first','second','third','last']);
  s.addMessage(request);
  start('fresh');
  assert.equal(taskState(s.getActivePanel()).retrying,false);
  assert.deepEqual(visible(),[...prior,'last',request.content]);
});

test('restored history keeps independent attempts and trusts a cancellation over generic failure copy', () => {
  const messages: ChatMessage[] = [];
  for (const [id, status] of [['earlier','failed'], ['later','cancelled']]) {
    messages.push({role:'user', content:'制作手机壳'}, {
      role:'assistant', content:'CAD 任务执行失败',
      result:{success:false, workflow_run_id:id, task_status:status, error:{type:'RuntimeError',message:'历史诊断'}},
    });
  }
  const visible = taskHistory({messages},'later',false);
  assert.deepEqual(visible.map(row => row.summary), ['制作手机壳','此前任务失败','制作手机壳']);
  assert.equal(visible[1].folded,true);
  assert.equal(visible[1].message.result?.error?.message,'历史诊断');
  assert.equal(taskHistory({messages},'next',false).at(-1)?.summary,'此前任务已取消');
});

test('the chat records one reply per workflow across replay and preserves the outcome of a failed edit', () => {
  const p = panel();
  const s = useSessionStore.getState();
  s.addMessage({role: 'user', content: '制作底板'});
  s.setResult({success: true, workflow_run_id: 'plate', files: {stl: '/plate.stl'}}, p.id);
  s.applyDurableSnapshot(snapshot('plate', 'succeeded'), p.id);
  s.beginGeneration();
  s.addMessage({role: 'user', content: '扩大中心孔'});
  s.setDurableWorkflowStarted({workflow_run_id: 'hole', project_id: 'project', branch_id: 'branch',
    expected_base_revision_id: 'plate', panel_id: p.id, status: 'pending'});
  const failure = snapshot('hole', 'failed');
  s.applyDurableSnapshot(failure, p.id);
  s.applyDurableSnapshot(failure, p.id);
  assert.deepEqual(s.getActivePanel().messages.map(({role, content}) => [role, content]), [
    ['user', '制作底板'], ['assistant', 'CAD 模型已生成'],
    ['user', '扩大中心孔'], ['assistant', '本次任务失败'],
  ]);
  assert.equal(s.getActivePanel().messages.at(-1)?.result?.error?.message, '模型服务额度不足');
});

test('a detailed result arriving after a terminal snapshot is retained in the thread', () => {
  const p = panel();
  const s = useSessionStore.getState();
  const initial = snapshot('plate', 'succeeded');
  s.applyDurableSnapshot(initial, p.id);
  s.setResult({success: true, workflow_run_id: 'plate', code: 'editable code', files: {stl: '/plate.stl'}}, p.id);
  s.applyDurableSnapshot(initial, p.id);
  const replies = s.getActivePanel().messages.filter(message => message.result?.workflow_run_id === 'plate');
  assert.equal(replies.length, 1);
  assert.equal(replies[0].result?.code, 'editable code');
  assert.equal(replies[0].result?.files?.stl, '/plate.stl');
});

test('the five phases separate task outcome from saving and document sync', () => {
  const p=panel(); const s=useSessionStore.getState();
  assert.equal(taskState(s.getActivePanel()).phase,'needs_input');
  s.beginGeneration();
  assert.equal(taskState(s.getActivePanel()).phase,'running');
  s.setDurableWorkflowStarted({workflow_run_id:'one',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'pending'});
  s.applyDurableSnapshot(snapshot('one','failed'),p.id);
  assert.equal(taskState(s.getActivePanel()).phase,'failed');
  assert.equal(taskState(s.getActivePanel()).quota,true);
  s.beginGeneration();
  assert.equal(taskState(s.getActivePanel()).phase,'running');
  assert.equal(taskState(s.getActivePanel()).quota,false);
  s.setDurableWorkflowStarted({workflow_run_id:'two',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'pending'});
  const candidate = {...snapshot('two','succeeded'), change_set:{id:'candidate',status:'proposed',candidate_revision_id:'rev',base_revision_id:'base'}} as DurableTaskSnapshot;
  s.applyDurableSnapshot(candidate,p.id);
  assert.equal(taskState(s.getActivePanel()).phase,'candidate');
  s.applyDurableSnapshot({...candidate,change_set:{...candidate.change_set!,status:'committed'}},p.id);
  assert.equal(taskState(s.getActivePanel()).phase,'saved');
});

test('cancelled tasks stop, with an explicit title and no confirmation spinner', () => {
  const p=panel();const s=useSessionStore.getState();
  s.applyDurableSnapshot(snapshot('one','cancelled'),p.id);
  assert.equal(taskState(s.getActivePanel()).running,false);
  assert.equal(taskState(s.getActivePanel()).title,'任务已取消');
});

test('reviewing an older candidate cannot overwrite a newer running task', () => {
  const p=panel();const s=useSessionStore.getState();
  s.applyDurableSnapshot(snapshot('new','running'),p.id);
  s.applyDurableChangeSet({id:'old-candidate',source_workflow_run_id:'old',status:'committed',workflow_status:'succeeded'} as Parameters<typeof s.applyDurableChangeSet>[0],p.id);
  assert.equal(s.getActivePanel().durable?.workflowRunId,'new');
  assert.equal(taskState(s.getActivePanel()).phase,'running');
});

test('a rejected submission stops before acceptance without attributing the error to the previous task', () => {
  const p = panel(); const s = useSessionStore.getState();
  s.applyDurableSnapshot(snapshot('previous', 'failed'), p.id);
  s.beginGeneration();
  s.addMessage({role: 'user', content: '将孔径改为 7 mm'});
  s.setResult({success: false, submission_outcome: 'rejected', submission_id: 'request',
    error: {type: 'StaleBaseRevision', message: '版本已更新，请重新确认'}}, p.id);
  const current = taskState(s.getActivePanel());
  assert.equal(s.getActivePanel().submissionPending, false);
  assert.equal(current.phase, 'failed');
  assert.equal(current.taskId, null);
  assert.equal(current.errorCode, 'StaleBaseRevision');
  assert.equal(current.objective, '将孔径改为 7 mm');
  assert.equal(current.quota, false);
  s.applyDurableSnapshot(snapshot('previous', 'failed'), p.id);
  assert.equal(taskState(s.getActivePanel()).errorCode, 'StaleBaseRevision');
  s.beginGeneration();
  assert.equal(taskState(s.getActivePanel()).phase, 'running');
  assert.equal(taskState(s.getActivePanel()).errorMessage, '');
});

test('terminal workflow status supersedes an earlier prepared confirmation', () => {
  for (const status of ['cancelled', 'failed', 'succeeded']) {
    const p = panel(); const s = useSessionStore.getState();
    s.applyDurableSnapshot({...snapshot('legacy', 'running'), last_event_sequence: 0}, p.id);
    s.applyDurableEvent({id: 'prepared', workflow_run_id: 'legacy', sequence: 1,
      event_type: 'source.prepared', payload: {needs_confirmation: true}, occurred_at: new Date().toISOString()}, p.id);
    s.applyDurableSnapshot({...snapshot('legacy', status), change_set: status === 'succeeded'
      ? {id: 'candidate', status: 'pending_review'} : undefined} as DurableTaskSnapshot, p.id);
    assert.equal(s.getActivePanel().result?.needs_confirmation, false);
    assert.equal(taskState(s.getActivePanel()).phase, status === 'succeeded' ? 'candidate' : status === 'cancelled' ? 'cancelled' : 'failed');
  }
});

test('an uncertain submission shows the recovery state without reusing an older quota failure', () => {
  const p=panel(); const s=useSessionStore.getState();
  s.applyDurableSnapshot(snapshot('old','failed'), p.id);
  s.beginGeneration(); s.setError('任务是否受理尚未确认',p.id);
  const current=taskState(s.getActivePanel());
  assert.equal(current.phase,'needs_input');
  assert.equal(current.title,'等待确认任务是否受理');
  assert.equal(current.taskId,null);
  assert.equal(current.quota,false);
  s.setDurableWorkflowStarted({workflow_run_id:'new',project_id:'project',branch_id:'branch',expected_base_revision_id:'base',panel_id:p.id,status:'running'});
  assert.equal(taskState(s.getActivePanel()).phase,'running');
});

test('parameter and restore failures return to their own operation entry rather than replaying expired leases', () => {
  const p=panel(); const s=useSessionStore.getState();
  for (const [field,recovery] of [['structured_modification','properties'],['revision_restore','versions']]) {
    s.applyDurableSnapshot({...snapshot('one','failed'),kind:'mcad.agent.v2.modify',
      request_payload:{...snapshot('one','failed').request_payload,[field]:{}}},p.id);
    assert.equal(taskState(s.getActivePanel()).recovery,recovery);
  }
});
