import assert from 'node:assert/strict';
import test from 'node:test';
import { useSessionStore } from '../src/stores/sessionStore.ts';
import { failurePresentation, taskState } from '../src/adapters/taskState.ts';
import type { DurableTaskSnapshot } from '../src/types/index.ts';

import { summarizeChecks, taskProgress } from '../src/adapters/taskProgress.ts';
import { durableEventStep, durableResultNeedsCommit } from '../src/adapters/durableTaskAdapter.ts';
import { adaptArtifacts, adaptEngineeringProject } from '../src/adapters/projectAdapter.ts';
import { linkedFeatures, matchesFrame, measuredExtents, quickFiles } from '../src/adapters/previewExport.ts';

const store = useSessionStore.getState();
const snapshot = (status: string): DurableTaskSnapshot => ({
  id:'task', project_id:'project', kind:'mcad.agent.v2.modify', status, last_event_sequence:12,
  request_payload:{branch_id:'doc',objective:'调整底座',operation:'modify'},
});
const change = {id:'cs', status:'pending_review', base_revision_id:'a', candidate_revision_id:'b', objective:'调整底座'};

test('V6 never credits an old head, a rejected change or empty results as a save', () => {
  for (const status of ['rejected','rolled_back','changes_requested',undefined]) {
    store.reset();
    store.applyDurableSnapshot({...snapshot('succeeded'), change_set: status ? {...change,status} : null});
    const task = taskState(store.getActivePanel(), {fcstd:{}, head_revision_id:'a'} as never);
    assert.notEqual(task.phase, 'saved');
    assert.equal(task.changeStatus,status);
  }
});

test('V6 timeout and cancellation survive late result messages', () => {
  for (const status of ['timed_out','cancelled']) {
    store.reset();
    store.applyDurableSnapshot(snapshot(status));
    store.setResult({workflow_run_id:'task',success:true,files:{stl:'/api/files/task/model.stl'}});
    assert.equal(taskState(store.getActivePanel()).status,status);
    assert.equal(taskState(store.getActivePanel()).phase,status === 'cancelled' ? 'cancelled' : 'failed');
  }
});

test('V6 review transitions ignore stale workflow details and delayed receipts', () => {
  store.reset();
  const apply = (status:string, workflow_status = 'succeeded', branch_id = 'doc') =>
    store.applyDurableChangeSet({...change, status, workflow_status, branch_id,
      source_workflow_run_id:'task', project_id:'project'} as Parameters<typeof store.applyDurableChangeSet>[0]);
  const state = () => taskState(store.getActivePanel());
  store.applyDurableSnapshot({...snapshot('succeeded'), change_set:change});
  apply('accepted','running');
  assert.equal(state().status, 'succeeded');
  assert.equal(state().waitingForSave, true);
  assert.equal(state().phase, 'candidate');
  store.applyDurableSnapshot({...snapshot('succeeded'), change_set:change});
  apply('committed','succeeded','other');
  assert.equal(state().changeStatus, 'accepted');
  apply('committed');
  assert.equal(state().phase, 'saved');
  apply('rolled_back');
  apply('committed');
  store.applyDurableSnapshot({...snapshot('succeeded'),change_set:{...change,status:'committed'}});
  assert.equal(state().changeStatus, 'rolled_back');
  assert.notEqual(state().phase, 'saved');
});

test('V6 distinguishes service setup, account quota and unknown errors without displaying diagnostics', () => {
  const message = 'DEEPSEEK_API_KEY is required for DeepSeek Flash';
  for (const text of [message, 'RuntimeError: ' + message,
    'DEEPSEEK_API_KEY is required when LLM_PROVIDER=deepseek',
    'RuntimeError: MOONSHOT_API_KEY is required when LLM_PROVIDER=moonshot']) {
    const ui = failurePresentation('RuntimeError', text);
    assert.equal(ui.configuration, true);
    assert.equal(ui.quota, false);
    assert.doesNotMatch(ui.title, /API_KEY/);
  }
  assert.equal(failurePresentation('ProviderQuotaError').quota, true);
  assert.equal(failurePresentation('ProviderConnectionError').configuration, false);
  assert.equal(failurePresentation('ProviderStreamInterrupted').title, '模型响应中断，本次未自动重发');
  assert.equal(failurePresentation('RuntimeError', '额度不足').title, '本次任务失败');
});

test('V6 failed structured operations return to their own editors', () => {
  for (const [operation,target] of [['structured_modification','properties'],['revision_restore','versions']]) {
    store.reset();
    const failed = snapshot('failed');
    store.applyDurableSnapshot({...failed,request_payload:{...failed.request_payload,[operation]:{}}});
    assert.equal(taskState(store.getActivePanel()).recovery, target);
  }
});

test('V6 snapshot preserves each downloadable file of the same format', () => {
  store.reset();
  const artifacts=['left.step','right.step'].map(filename=>({id:filename, filename, artifact_kind:'step',
    revision_id:'b', content_type:'model/step',size_bytes:42, sha256:'', download_url:'/api/files/task/'+filename}));
  store.applyDurableSnapshot({...snapshot('succeeded'),change_set:change,artifacts});
  assert.deepEqual(store.getActivePanel().result?.task_artifacts,artifacts);
});

function event(sequence:number, message:string, event_type='step.state_changed', workflow_run_id='task') {
  return durableEventStep({sequence,workflow_run_id,event_type,payload:{},projection:{
    stage:'modeling',message,label:'执行建模',status:'running',
  }} as never,12);
}

test('V6 progress isolates tasks and merges replay without typing heartbeats or old messages', () => {
  store.reset();
  store.applyDurableSnapshot(snapshot('running'));
  const task=taskState(store.getActivePanel());
  const history=[event(10,'第一步'),event(11,'第二步'),event(12,'第三步'),event(12,'重复内容'),
    event(13,'其他任务','step.state_changed','other'),event(14,'心跳','attempt.heartbeat')];
  const replay=taskProgress(task,null,history);
  assert.equal(replay.line.animate,false);
  assert.deepEqual(replay.recent.map(item=>item.text),['第三步','第二步','第一步']);
  const live=taskProgress(task,event(13,'新进度'),history);
  assert.deepEqual(live.line,{text:'新进度',sequence:13,animate:true});
  assert.equal(taskProgress(task,event(15,''),[]).line.text,'正在生成模型');
});

test('V6 task decisions interrupt progress and supersede contrary late snapshots', () => {
  for (const status of ['waiting_confirmation','cancelling','cancelled','failed','timed_out','succeeded']) {
    store.reset();
    store.applyDurableSnapshot({...snapshot(status),change_set:change});
    if (['cancelled','failed','timed_out','succeeded'].includes(status)) {
      store.applyDurableSnapshot({...snapshot(status==='succeeded'?'failed':'succeeded'),last_event_sequence:15});
    }
    const task=taskState(store.getActivePanel());
    assert.equal(task.status,status);
    const {line}=taskProgress(task,event(15,'过期的进度'),[]);
    assert.equal(line.text,task.title);
    assert.equal(line.animate,false);
  }
});

test('V6 quick files preserve repeated formats and reject other revisions, internal files and unrelated requests', () => {
  const doc='00000000-0000-0000-0000-000000000001';
  const identity={documentId:doc,viewedRevisionId:'a'} as never;
  const names=['step:left.step','step:right.step','stl','visual_render','state','solver_log','zip'];
  const files=Object.fromEntries(names.map((name,i)=>[name,'/api/documents/'+doc+'/artifacts/'+doc.slice(0,-1)+i]));
  const result={branch_id:doc,revision_id:'a',files,success:true};
  const jobs=adaptArtifacts(result).map(artifact=>({id:artifact.id,artifact,status:'available'})) as never;
  const selected=quickFiles(jobs,result,identity);
  assert.deepEqual(selected.map(item=>item.name),['left.step','right.step','model.stl','verification.png']);
  assert.deepEqual(quickFiles(jobs,{...result,revision_id:'b'},identity),[]);
  assert.deepEqual(quickFiles(jobs,{...result,files:{}},identity),[]);
  const old={request_id:'old',success:true,files:{stl:'/api/files/another/model.stl'}};
  assert.deepEqual(quickFiles(adaptArtifacts(old).map(artifact=>({artifact,status:'available'})) as never,old,null),[]);
});

test('V6 only links visible native instances and checks the drawn revision or STL address', () => {
  const frame={kind:'native' as const,documentId:'doc',revisionId:'a',featureIds:['box','invalid']};
  assert.equal(matchesFrame(frame,{documentId:'doc',viewedRevisionId:'b'} as never),false);
  assert.equal(matchesFrame(frame,{documentId:'other',viewedRevisionId:'a'} as never),false);
  assert.equal(matchesFrame({kind:'stl',url:'/a.stl'},null,'/b.stl'),false);
  assert.deepEqual(linkedFeatures([{id:'box',label:'外壳',is_valid:true},
    {id:'slot',label:'槽组'},{id:'invalid',label:'孔',is_valid:false}] as never,frame),[{id:'box',label:'外壳'}]);
});

test('V6 saved status requires evidence of the actual model on the current head', () => {
  for(const [kind,revision,expected] of [['state','a',false],['step','b',false],['stl','a',true]] as const) {
    store.reset();
    const artifact={id:'file',revision_id:revision,artifact_kind:kind,filename:'test.'+kind,
      download_url:'/api/files/task/test.'+kind,sha256:'',size_bytes:42,content_type:'model/'+kind};
    store.applyDurableSnapshot({...snapshot('succeeded'),artifacts:[artifact]});
    const state=taskState(store.getActivePanel(),{fcstd:{},head_revision_id:'a'} as never);
    assert.equal(state.phase==='saved',expected);
  }
});

test('V6 reconnect suppresses typing for an already consumed event without moving the replay cursor', () => {
  store.reset();
  const running=snapshot('running');
  store.applyDurableSnapshot(running);
  store.applyDurableEvent({sequence:13,workflow_run_id:'task',event_type:'step.state_changed',payload:{}} as never);
  store.setStep(event(13,'正在生成模型'));
  for(const sequence of [13,14,15]) {
    store.applyDurableSnapshot({...running,last_event_sequence:sequence},undefined,sequence===13);
    const panel=store.getActivePanel();
    assert.equal(panel.durable?.lastEventSequence,13);
    assert.equal(taskProgress(taskState(panel),panel.currentStep,panel.stepHistory).line.animate,false);
  }
});


test('V6 ties descriptions to a unique plan step and merges consecutive identical updates', () => {
  const planned = {step_key:'case',description:'创建壳体和盖板'};
  const step = (sequence:number,message:string) => {
    const item = event(sequence,message,'attempt.started');
    return {...item,detail:{...item.detail,step_key:'case',step_kind:'agent_model'}};
  };
  const taskWith = (steps:typeof planned[]) => {
    store.reset();
    store.applyDurableSnapshot({...snapshot('running'),agent:{plan:{steps}} as never});
    return taskState(store.getActivePanel());
  };
  const standard = '执行建模正在隔离环境中执行';
  const progress = taskProgress(taskWith([planned]),step(13,standard),[step(12,standard)]);
  assert.deepEqual(progress.recent,[{text:'正在生成模型',sequence:13,animate:false,description:planned.description}]);
  const specific = taskProgress(taskWith([planned,planned]),step(14,'正在核验两处装配面'),[]);
  assert.deepEqual(specific.line,{sequence:14,text:'正在核验两处装配面',animate:true});
});

test('the live line omits verbose plans, worker diagnostics and attempt bookkeeping', () => {
  store.reset();
  const plan = {step_key:'body',description:'生成壳体和顶盖并检查装配间隙。'.repeat(7)};
  store.applyDurableSnapshot({...snapshot('running'),agent:{plan:{steps:[plan]}} as never});
  const task = taskState(store.getActivePanel());
  const update = (sequence:number, message:string, type:string) => {
    const item = event(sequence,message,type);
    return {...item,detail:{...item.detail,step_key:'body',step_kind:'agent_model'}};
  };
  const active = update(13,'执行建模正在隔离环境中执行','attempt.started');
  assert.deepEqual(taskProgress(task,active,[]).line,{sequence:13,text:'正在生成模型',animate:true});
  const queued = update(14,'执行建模执行尝试已创建','attempt.created');
  assert.equal(taskProgress(task,queued,[active]).line.text,'正在生成模型');
  const failure = {...update(15,'kernel traceback '.repeat(80),'step.state_changed'),status:'failed' as const};
  assert.equal(taskProgress(task,failure,[active]).line.text,'步骤执行失败');
  assert.equal(taskProgress(task,update(16,'长段过程说明'.repeat(50),'attempt.started'),[]).line.text,'正在生成模型');
});

test('expanded progress is bounded to recent distinct actions with no plan, attempt or validation payloads', () => {
  const kinds = ['agent_requirements','agent_decompose','agent_plan','agent_freecad_operations',
    ...Array.from({length:16},()=>['agent_geometry_validation','agent_freecad_repair']).flat(),
    'agent_geometry_validation'];
  const steps = kinds.map((kind,i)=>({kind,id:'run-'+i,step_key:'private-'+i,
    status:'succeeded',attempt_count:3,error_message:'private diagnostic'}));
  const recorded = {...snapshot('failed'),steps,agent:{plan:{steps:[
    {step_key:'future',description:'尚未执行'.repeat(200),affected_object_ids:['private object']},
  ]},validations:[{gate:'geometry',evidence_id:'v1',issues:['private issue'],outcome:'failed'}]}} as DurableTaskSnapshot;
  const {highlights} = taskProgress({snapshot:recorded} as never,null,[]);
  assert.deepEqual(highlights,[
    {kind:'agent_freecad_operations',status:'succeeded'},
    {kind:'agent_freecad_repair',status:'succeeded'},
  ]);
  const failed = {...steps.at(-1)!,status:'failed'};
  const task = {snapshot:{...recorded,steps:[...steps.slice(0,-1),failed]}} as never;
  assert.deepEqual(taskProgress(task,null,[]).highlights.at(-1),{kind:failed.kind,status:'failed'});
});

test('a current step or an unstarted plan alone does not show an empty progress arrow', () => {
  const step = {kind:'agent_plan',step_key:'plan',status:'running'};
  const task = {snapshot:{steps:[step],agent:{plan:{steps:[{description:'后续规划'}]}}}} as never;
  assert.deepEqual(taskProgress(task,null,[]).highlights,[]);
});

test('check summaries show the latest verdict per gate while preserving older evidence and uncertainty', () => {
  const check = (gate: string, outcome: string, id: string) =>
    ({gate,outcome,mode:'required',evidence_id:id,evidence_hash:id,issues:[],violations:[]});
  const checks = [check('geometry','failed','first'),check('visual','indeterminate','second'),
    check('geometry','passed','third'),check('dfm','failed','fourth'),check('bom','disabled','fifth')];
  const summary = summarizeChecks(checks);
  assert.equal(summary.count,4);
  assert.equal(summary.repeated,true);
  assert.equal(summary.initial?.evidence_id,'third');
  assert.deepEqual(summary.groups.get('passed'),['geometry']);
  assert.deepEqual(summary.groups.get('failed'),['dfm']);
  assert.deepEqual(summary.groups.get('indeterminate'),['visual','bom']);
  assert.equal(summary.hasRisk,true);
  assert.deepEqual(checks.map(c=>c.evidence_id),['first','second','third','fourth','fifth']);
  const repaired = summarizeChecks([checks[0],checks[2]]);
  assert.equal(repaired.count,1);
  assert.equal(repaired.hasRisk,false);
  assert.equal(summarizeChecks([]).count,0);
  assert.equal(summarizeChecks([]).initial,undefined);
});

test('V6 reports measured dimensions only for a validated, unambiguous instance', () => {
  const bounds={min:[-1.5,5,0],max:[2.5,10,1.25]};
  assert.equal(measuredExtents(bounds),'4 × 5 × 1.25 mm');
  for (const max of [[0,6],[4,2,1],[-1.5,5,0],[4,6,Infinity],[4,NaN,1]]) {
    assert.equal(measuredExtents({...bounds,max}),undefined);
  }
  const feature={id:'x',label:'底座',shape:{bounds_mm:bounds},is_valid:true};
  const frame={kind:'native' as const,documentId:'doc',revisionId:'a',featureIds:['x']};
  assert.equal(linkedFeatures([feature] as never,frame)[0].size,'4 × 5 × 1.25 mm');
  assert.equal(linkedFeatures([feature] as never,{...frame,featureIds:['x','x']})[0].size,undefined);
  assert.equal(linkedFeatures([{...feature,is_valid:undefined}] as never,frame)[0].size,undefined);
});

test('a retained result from an older workflow cannot block the next edit after failure', () => {
  const result={workflow_run_id:'previous',change_set_id:'review',revision_id:'b',success:true};
  assert.equal(durableResultNeedsCommit(result,'a',null,'failed'),false);
  assert.equal(durableResultNeedsCommit(result,'a',null,'previous'),true);
  assert.equal(durableResultNeedsCommit(result,'b','committed','previous'),false);
  assert.equal(durableResultNeedsCommit(result,'a',null),true);
});

test('a tool run belongs to its persisted plan even after replay and retry', () => {
  const recorded = {...snapshot('succeeded'), steps:[
    {id:'tool',step_key:'tool-0-model-main',plan_step_key:'model-main',status:'succeeded',kind:'agent_freecad_operations',attempt_count:2}],
    agent:{plan:{steps:[{step_key:'model-main',description:'中心 Ø6 通孔'}]}}} as DurableTaskSnapshot;
  const {records} = taskProgress({snapshot:recorded} as never,null,[]);
  assert.equal(records.length,1);
  assert.equal(records[0].step?.id,'tool');
  assert.equal(records[0].plan?.description,'中心 Ø6 通孔');
});

test('empty restored project has a usable active panel', () => {
  store.loadSession('empty', []);
  const state = useSessionStore.getState();
  assert.equal(state.activePanelId,state.panels[0].id);
});

test('workspace titles follow a renamed conversation and use the first request for unnamed panels', () => {
  store.reset();
  store.addMessage({role:'user',content:'创建一个底座'});
  const projectName = () => adaptEngineeringProject('session',store.getActivePanel()).project.name;
  assert.equal(projectName(),'创建一个底座');
  store.renamePanel(store.getActivePanel().id,'实验台底座');
  assert.equal(projectName(),'实验台底座');
});
