import type { EngineeringStage, Project, Task } from "../../types/engineering";
import { Icon } from "../ui/Icon";

const STATUS = {
  not_started: { label: "未开始", className: "bg-[var(--subtle)] text-[var(--muted)]" },
  in_progress: { label: "进行中", className: "bg-[var(--agent-soft)] text-[var(--agent)]" },
  awaiting_confirmation: { label: "等待确认", className: "bg-amber-50 text-amber-800" },
  completed: { label: "已完成", className: "bg-emerald-50 text-emerald-700" },
  issue: { label: "存在问题", className: "bg-red-50 text-red-700" },
} as const;

interface ProjectFlowProps {
  project: Project;
  stages: EngineeringStage[];
  task: Task | null;
  onOpenStage: (stage: EngineeringStage) => void;
}

export default function ProjectFlow({ project, stages, task, onOpenStage }: ProjectFlowProps) {
  const supported = stages.filter(stage => !stage.limitation);
  const unavailable = stages.filter(stage => !!stage.limitation);
  return (
    <section className="ww-design-page">
      <div className="ww-design-content">
        <p className="ww-breadcrumb"><Icon name="layers" size={16}/><span data-i18n-skip>{project.name}</span></p>
        <h1 className="type-display-heading">项目流程</h1>
        {task && <div className="ww-flow-task" role="status">
          <span aria-hidden className="ww-progress-wave"><i/><i/><i/><i/></span>
          <div><p>{task.title}</p>{task.detail && task.title !== task.detail && <p className="type-caption">{task.detail}</p>}</div>
        </div>}
        <section className="ww-stages" aria-label="工程流程">
          {supported.map((stage, index) => {
            const meta = STATUS[stage.status];
            return <div className="ww-stage" key={stage.id} data-status={stage.status}>
              <span aria-hidden className="ww-stage-index">{stage.status === "completed" ? "✓" : index + 1}</span>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="type-section-heading">{stage.title}</h2>
                  <span className={`rounded-full px-2 py-0.5 type-caption ${meta.className}`}>{meta.label}</span>
                </div>
                <p className="mt-1 type-body text-[var(--muted)]">{stage.summary}</p>
              </div>
              <button className="workspace-button" disabled={!stage.available} onClick={() => onOpenStage(stage)} type="button">
                {stage.actionLabel}{stage.available && <Icon name="chevron-right" size={14}/>}
              </button>
            </div>;
          })}
        </section>
        {unavailable.length > 0 && <details className="ww-unavailable">
          <summary>暂未接入</summary>
          {unavailable.map(stage=><p key={stage.id}><strong>{stage.title}</strong> {stage.limitation}</p>)}
        </details>}
      </div>
    </section>
  );
}
