import { lazy, Suspense, useLayoutEffect, useRef, useState } from "react";
import { reviewFeatureId, type RenderedFrame } from "../../adapters/previewExport";
import type { NativeReview } from "../../types/engineering";

import { WorkspaceDialog } from "../common/WorkspaceOverlay";

const DocumentSceneViewer = lazy(() => import("../viewer/DocumentSceneViewer"));

const actions = { added: "新增", modified: "已修改", removed: "移除" };
const outcomes = { passed: "通过", failed: "未通过", indeterminate: "未验证" };
const fieldLabels: Record<string, string> = {
  solver: "约束状态", sketch_constraints_sha256: "草图约束", expressions: "驱动表达式",
  global_placement: "位置", out: "依赖关系", structure: "成员关系",
  geometry_sha256: "几何", shape: "几何", label: "名称", type_id: "类型", is_valid: "有效性",
  release_component: "交付范围",
};

function Omitted({ count }: { count: number }) {
  return count > 0 ? <p className="type-caption text-[var(--muted)]"><span>未展开的记录数</span> {count}</p> : null;
}

export default function NativeReviewPanel({ review, revision, documentId, onPreviewBlocked, designOnly }: {
  designOnly?: boolean;
  onPreviewBlocked: (value: boolean) => void; review: NativeReview; revision: string; documentId?: string;
}) {
  const preview = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [frame, setFrame] = useState<RenderedFrame | null>(null);
  const [highlight, setHighlight] = useState<string | null>(null);
  const [large, setLarge] = useState(false);
  const ready = frame?.kind === "native" && frame.documentId === documentId && frame.revisionId === revision;
  useLayoutEffect(() => {
    onPreviewBlocked(expanded && !ready);
    return () => onPreviewBlocked(false);
  }, [expanded, ready, onPreviewBlocked]);
  const selected = review.objects.find(row => row.name === highlight);
  const viewer = documentId && <Suspense fallback={<p role="status">正在加载模型…</p>}>
    <DocumentSceneViewer inline documentId={documentId} revisionId={revision} onFrame={setFrame}
      hovered={highlight ? reviewFeatureId(frame, documentId, revision, highlight) : null}
      reviewBounds={selected?.bounds} />
  </Suspense>;
  return <section className="min-w-0 space-y-2 [overflow-wrap:anywhere]" aria-label="原生模型变化">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="type-section-heading text-[var(--ink)]">原生模型变化</h3>
      {documentId && <button className="workspace-button" type="button" aria-expanded={expanded}
        onClick={() => { setExpanded(!expanded); setFrame(null); setHighlight(null); }}>
        {expanded ? "收起候选模型" : "查看候选模型"}
      </button>}
    </div>
    {expanded && documentId && <div ref={preview} className="ww-review-preview sticky top-0 z-10 overflow-hidden rounded-lg border border-[var(--line)] bg-white">
      {!large && viewer}
      <button type="button" className="workspace-button absolute right-2 top-2 z-10" onClick={() => setLarge(true)}>放大查看</button>
      {selected?.bounds && <span className="pointer-events-none absolute bottom-1 left-2 bg-white/90 px-1 type-caption text-amber-800">特征包围盒</span>}
      <WorkspaceDialog open={large} title="候选模型" onClose={() => setLarge(false)}>
        <div className="ww-review-large">{viewer}</div>
      </WorkspaceDialog>
    </div>}
    <p className="type-caption text-[var(--muted)]">{designOnly ? "对象变化仅供定位，本次未启用独立验收。" : review.comparable
      ? "从基准版本到候选版本。对象差异仅供定位，验收以独立检查为准。"
      : "缺少可比较的基准模型，以下仅展示候选模型的检查结果。"}</p>
    {review.incompleteObjects > 0 && <p className="type-caption text-amber-800">
      部分对象缺少可比字段，变化列表仅展示能核实的差异。
    </p>}
    {review.comparable && !review.objects.length && review.incompleteObjects === 0 &&
      <p className="type-body">未记录到对象变化</p>}
    <ul className="divide-y divide-[var(--line)]">
      {review.objects.map(row => {
        const target = row.change !== "removed" && ready &&
          (row.bounds || reviewFeatureId(frame, documentId, revision, row.name)) && row.name;
        const fields = [...new Set(row.fields.map(k => fieldLabels[k]).filter(Boolean))];
        return <li key={row.name} className="space-y-1 py-2">
          <div className="flex items-center gap-2 type-body">
            <span className="shrink-0 text-[var(--muted)]">{actions[row.change]}</span>
            <strong data-i18n-skip>{row.name}</strong>
            {target && <button className="workspace-button ml-auto shrink-0" type="button"
              aria-pressed={highlight === target} onClick={() => {
                setHighlight(highlight === target ? null : target);
                if (highlight !== target) preview.current?.scrollIntoView({block:"nearest"});
              }}>
              {highlight === target ? "取消高亮" : "高亮"}
            </button>}
          </div>
          {row.change === "modified" && !!fields.length && <div className="flex flex-wrap gap-x-3 type-caption text-[var(--muted)]">
            {fields.map(label => <span key={label}>{label}</span>)}
          </div>}
          {(row.before || row.after) && <p className="type-caption">
            <span>外形尺寸</span> <span data-i18n-skip>{row.before === row.after ? row.before
              : `${row.before ?? "—"} → ${row.after ?? "—"}`}</span>
          </p>}
          {row.centerChange && <p className="type-caption">
            <span>包围盒中心 (X, Y, Z)</span> <span className="block sm:inline" data-i18n-skip>{row.centerChange}</span>
          </p>}
          {row.parameters.map(p => <p key={p.id} className="flex flex-wrap justify-between gap-x-3 type-caption" data-i18n-skip>
            <span>{p.id}</span><span>{p.before} → {p.after}</span>
          </p>)}
          <Omitted count={row.omitted} />
        </li>;
      })}
    </ul>
    <Omitted count={review.omittedObjects} />
    {!!review.checks.length && <h4 className="type-section-heading">独立几何检查</h4>}
    {review.checks.map(check => <div key={check.id} className="flex items-baseline gap-2 type-body">
      <span className={check.outcome === "passed" ? "shrink-0 text-emerald-700" : "shrink-0 text-amber-800"}>
        {outcomes[check.outcome]}
      </span>
      <div>
        <span data-i18n-skip>{check.condition}</span>
        <p className="type-caption tabular-nums text-[var(--muted)]">
          <span>目标</span> <span>{check.expected}</span>
          {check.actual && <> · <span>{check.measuredLabel}</span> <span>{check.actual}</span></>}
        </p>
      </div>
    </div>)}
    <Omitted count={review.omittedChecks} />
    {review.unverified.map((reason, i) => <p key={i} className="type-body text-amber-800">
      <span>未验证</span> <span data-i18n-skip>{reason}</span>
    </p>)}
    <Omitted count={review.omittedLimits} />
  </section>;
}
