import type { DurableAgentValidationProjection, DurableTaskSnapshot, StepUpdate } from "../types";
import type { taskState } from "./taskState";

type Task = ReturnType<typeof taskState>;
type RecordedStep = NonNullable<DurableTaskSnapshot["steps"]>[number];
type PlanStep = { key?: string; description?: string; kind?: string; objects: string[] };
export type ProgressSource = {currentStep: StepUpdate | null; stepHistory: readonly StepUpdate[]};
export type ProgressItem = { sequence: number; text: string; animate: boolean; description?: string };
export type ProgressRecord = {
  id: string;
  status?: string;
  plan?: PlanStep;
  step?: RecordedStep;
  check?: DurableAgentValidationProjection;
  event?: ProgressItem;
  update?: StepUpdate;
};
export type TaskProgress = { line: ProgressItem; recent: ProgressItem[]; records: ProgressRecord[] };

const stages: Record<string, string> = {
  planning: "正在整理设计需求", modeling: "正在生成模型", validation: "正在检查模型",
  repair: "正在修复模型", review: "正在准备审阅", delivery: "正在准备交付文件",
};
const geometry = { name: "校验几何", active: "正在校验几何" };
const visual = { name: "检查外观", active: "正在检查外观" };
const dfm = { name: "检查制造条件", active: "正在检查制造条件" };
const modeling = { name: "执行建模", active: stages.modeling };
const repair = { name: "自动修复", active: stages.repair };
export const progressLabels: Record<string, { name: string; active: string }> = {
  agent_requirements: { name: "确认需求依据", active: stages.planning },
  agent_decompose: { name: "拆解建模步骤", active: "正在拆解建模步骤" },
  agent_plan: { name: "制定执行计划", active: "正在制定执行计划" },
  agent_freecad_operations: { name: "构建原生特征", active: stages.modeling },
  agent_model: modeling, agent_modeling: modeling,
  agent_repair: repair, agent_visual_repair: repair, agent_freecad_repair: repair,
  agent_geometry_validation: geometry, agent_geometry: geometry,
  agent_visual_render: { name: "验证视图", active: "正在生成验证视图" },
  agent_visual_validation: visual, agent_visual: visual,
  agent_dfm_validation: dfm, agent_dfm: dfm,
  agent_seal: { name: "准备候选版本", active: "正在准备候选版本" },
};

function stringValue(text: unknown) {
  return typeof text === "string" && text ? text : undefined;
}

function planSteps(task: Task): PlanStep[] {
  const steps = task.snapshot?.agent?.plan?.steps;
  if (!Array.isArray(steps)) return [];
  // Ambiguous plan keys must stay visible without attaching them to an execution.
  const keys = new Set<string>(), repeated = new Set<string>();
  for (const step of steps) {
    const key = stringValue(step?.step_key);
    if (!key) continue;
    if (keys.has(key)) repeated.add(key);
    keys.add(key);
  }
  return steps.map(step => ({
    key: repeated.has(step?.step_key) ? undefined : stringValue(step?.step_key),
    description: stringValue(step?.description)?.trim(),
    kind: stringValue(step?.kind),
    objects: Array.isArray(step?.affected_object_ids) ? step.affected_object_ids.filter((id: unknown) => typeof id === "string") : [],
  }));
}

const activeEvents = new Set(["attempt.started", "attempt.leased", "step.state_changed"]);
function progressText(step: StepUpdate) {
  if (step.step === "attempt.heartbeat" || step.step === "heartbeat" ||
      step.step === "workflow.state_changed" || step.step === "workflow.created") return "";
  const message = step.projectionMessage?.trim();
  const fallback = progressLabels[String(step.detail?.step_kind)]?.active || stages[step.stage_id || ""];
  const label = step.detail?.label;
  const generic = label && (message === label + "进行中" || message === label + "正在隔离环境中执行");
  if (step.status === "running" && activeEvents.has(step.step) && fallback && generic) return fallback;
  // A stage fallback is only meaningful for an actual running step. Otherwise
  // bookkeeping events can appear in the record as new modeling instructions.
  if (!message || message === step.step || message === label ||
      step.step === "agent.candidate_build.state_changed" && step.stage_id !== "review") {
    return activeEvents.has(step.step) && step.status === "running" ? fallback || "" : "";
  }
  return message;
}

/** Events order the record. A snapshot supplies the durable step, attempts and evidence. */
export function taskProgress(task: Task, current: StepUpdate | null, history: readonly StepUpdate[]): TaskProgress {
  const snapshot = task.snapshot;
  const steps = snapshot?.steps ?? [];
  const keys = new Map(steps.map(step => [step.id, step.step_key]));
  const updates = new Map<number, StepUpdate>();
  for (const step of current ? [...history, current] : history) {
    const detail = step.detail, sequence = detail?.sequence;
    if (!task.taskId || detail?.source !== "durable_task_event" || detail.workflow_run_id !== task.taskId ||
        typeof sequence !== "number" || !Number.isSafeInteger(sequence) || sequence < 1 || updates.has(sequence)) continue;
    updates.set(sequence, step);
    const id = stringValue(detail.step_id) || stringValue(detail.step_run_id);
    const key = stringValue(detail.step_key);
    if (id && key && !keys.has(id)) keys.set(id, key);
  }

  const rows = new Map<string, ProgressRecord>();
  function record(id: string) {
    let row = rows.get(id);
    if (!row) {
      row = { id };
      rows.set(id, row);
    }
    return row;
  }

  // A partial replay can start midway through the snapshot's ordered step list.
  const indices = new Map(steps.map((step, i) => [step.step_key, i]));
  let next = 0;
  function includeSteps(end: number) {
    while (next <= end) {
      const step = steps[next++];
      const row = record("step:" + step.step_key);
      row.step = step;
      row.status = step.status;
    }
  }
  for (const [sequence, step] of [...updates].sort(([a], [b]) => a - b)) {
    const text = progressText(step);
    if (!text) continue;
    const detail = step.detail;
    const id = stringValue(detail?.step_id) || stringValue(detail?.step_run_id);
    const key = (id && keys.get(id)) || stringValue(detail?.step_key);
    const evidence = stringValue(detail?.evidence_id);
    if (key) includeSteps(indices.get(key) ?? -1);
    const row = record(evidence ? "check:" + evidence : key ? "step:" + key : id ? "id:" + id : "event:" + sequence);
    const animate = step.replayed === false && (row.event?.text !== text || row.event.animate);
    row.event = { sequence, text, animate };
    row.update = step;
    // An attempt may end while its step is still running. Only a newer step
    // transition can change the state already supplied by the snapshot.
    if (!row.step || (step.step === "step.state_changed" && sequence > (snapshot?.last_event_sequence ?? 0))) {
      row.status = step.status;
    }
  }
  includeSteps(steps.length - 1);
  planSteps(task).forEach((plan, index) => {
    const executions = plan.key ? steps.filter(step => (step.plan_step_key || step.step_key) === plan.key) : [];
    const linked = executions.length ? executions.map(step => record("step:" + step.step_key)) :
      [record(plan.key ? "step:" + plan.key : "plan:" + index)];
    for (const row of linked) {
      row.plan = plan;
      const description = plan.description;
      if (row.event && row.update?.status === "running" && activeEvents.has(row.update.step) &&
          description && description.length <= 130) row.event.description = description;
    }
  });
  for (const check of snapshot?.agent?.validations ?? []) record("check:" + check.evidence_id).check = check;

  const records = [...rows.values()];
  const events = records.filter((row): row is ProgressRecord & {event: ProgressItem} => !!row.event)
    .sort((a, b) => b.event.sequence - a.event.sequence);
  const recent = events.map(row => row.event);
  const executing = task.running && (task.status === "running" || task.status === "planning");
  const fallback = task.status === "pending" ? "正在等待执行" : executing
    ? progressLabels[snapshot?.agent?.current_step_kind || ""]?.active || stages[snapshot?.agent?.current_stage || ""] || (task.status === "planning" ? stages.planning : stages.modeling)
    : task.title;
  const latest = events[0];
  const activeKey = snapshot?.agent?.current_step_key;
  const active = activeKey ? rows.get("step:" + activeKey) : undefined;
  const behind = active?.status === "running" && latest?.step &&
    latest.event.sequence < (snapshot?.last_event_sequence ?? 0) &&
    (active !== latest || latest.update?.status === "queued");
  const line = executing && latest?.event && !behind ? latest.event : { sequence: 0, text: fallback, animate: false };
  return { line, recent, records };
}
