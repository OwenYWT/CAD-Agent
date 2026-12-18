import type { StepUpdate } from "../types";
import type { taskState } from "./taskState";

type Task = ReturnType<typeof taskState>;
export type ProgressSource = {currentStep: StepUpdate | null; stepHistory:readonly StepUpdate[]};
export type ProgressItem = { sequence: number; text: string; animate: boolean; description?: string };
export type TaskProgress = { line: ProgressItem; recent: ProgressItem[] };

const stages: Record<string, string> = {
  planning: "正在整理设计需求", modeling: "正在生成模型", validation: "正在检查模型",
  repair: "正在修复模型", review: "正在准备审阅", delivery: "正在准备交付文件",
};
const steps: Record<string, string> = {
  agent_requirements: "正在整理设计需求", agent_decompose: "正在拆解建模步骤", agent_plan: "正在制定执行计划",
  agent_freecad_operations: stages.modeling, agent_model: stages.modeling, agent_modeling: stages.modeling,
  agent_geometry_validation: "正在校验几何", agent_visual_render: "正在生成验证视图",
  agent_visual_validation: "正在检查外观", agent_dfm_validation: "正在检查制造条件",
  agent_geometry: "正在校验几何", agent_visual: "正在检查外观", agent_dfm: "正在检查制造条件",
  agent_seal: "正在准备候选版本",
};

// A step key is the only join between an AI-authored instruction and a running operation.
function planDescriptions(task: Task) {
  const descriptions = new Map<string, string>();
  const plan = task.snapshot?.agent?.plan?.steps;
  if (!Array.isArray(plan)) return descriptions;
  for (const step of plan) {
    if (typeof step?.step_key !== "string" || !step.step_key || typeof step.description !== "string") continue;
    descriptions.set(step.step_key, descriptions.has(step.step_key) ? "" : step.description.trim());
  }
  return descriptions;
}

const activeEvents = new Set(["attempt.started", "attempt.leased", "step.state_changed"]);
function progressText(step: StepUpdate) {
  if (step.step === "attempt.heartbeat" || step.step === "heartbeat" ||
      step.step === "workflow.state_changed" || step.step === "workflow.created") return "";
  const message = step.projectionMessage?.trim();
  const fallback = steps[String(step.detail?.step_kind)] || stages[step.stage_id || ""];
  const label = step.detail?.label;
  const generic = label && (message === label + "进行中" || message === label + "正在隔离环境中执行");
  if (step.status === "running" && activeEvents.has(step.step) && fallback && generic) return fallback;
  if (!message || message === step.step || message === step.detail?.label ||
      step.step === "agent.candidate_build.state_changed" && step.detail?.status !== "reviewable") return fallback || "";
  return message;
}

/** History belongs to the supplied panel. A task switch never borrows its predecessor's progress. */
export function taskProgress(task: Task, current: StepUpdate | null, history: readonly StepUpdate[]): TaskProgress {
  const items = new Map<number, ProgressItem>();
  const descriptions = planDescriptions(task);
  for (const step of current ? [...history, current] : history) {
    const detail = step.detail, sequence = detail?.sequence;
    if (!task.taskId || detail?.source !== "durable_task_event" || detail.workflow_run_id !== task.taskId ||
        typeof sequence !== "number" || !Number.isSafeInteger(sequence) || sequence < 1 || items.has(sequence)) continue;
    const text = progressText(step);
    if (!text) continue;
    const item: ProgressItem = {sequence, text, animate: step.replayed === false};
    const description = activeEvents.has(step.step) && step.status === "running" &&
      typeof detail.step_key === "string" && descriptions.get(detail.step_key);
    if (description && description.length <= 130) item.description = description;
    items.set(sequence, item);
  }
  const changes: ProgressItem[] = [];
  for (const item of [...items.values()].sort((a,b) => a.sequence - b.sequence)) {
    const last = changes.at(-1);
    if (last && last.text === item.text && last.description === item.description) {
      last.sequence = item.sequence;
      last.animate = last.animate && item.animate;
    } else changes.push(item);
  }
  const recent = changes.slice(-3).reverse();
  const executing = task.running && (task.status === "running" || task.status === "planning");
  const fallback = task.status === "pending" ? "正在等待执行" : executing
    ? steps[task.snapshot?.agent?.current_step_kind || ""] || stages[task.snapshot?.agent?.current_stage || ""] || (task.status === "planning" ? stages.planning : stages.modeling)
    : task.title;
  return {line: executing && recent.length ? recent[0] : {sequence:0, text:fallback, animate:false}, recent};
}
