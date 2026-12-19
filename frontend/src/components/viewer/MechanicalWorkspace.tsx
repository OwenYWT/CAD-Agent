import { lazy, Suspense, useState } from "react";
import type { GenerationResult, StepUpdate } from "../../types";
import type { DocumentViewIdentity, CloudDocument, SelectionContext } from "../../types/document";
import { viewLabel } from "../../adapters/documentView";
import { Icon } from "../ui/Icon";
import type { FrameObserver } from "../../hooks/useRenderedFrame";
import type { FeatureLinks } from "../agent/TaskProgressLine";
import QuickExportMenu, {type QuickExportTarget} from "./QuickExportMenu";
import Viewer2D from "../Viewer2D";
import ModelTree from "../workspace/ModelTree";
import { WorkspaceDialog } from '../common/WorkspaceOverlay';
import { useI18n } from '../../i18n/I18nContext';

const Viewer3D = lazy(() => import("../Viewer3D"));
const DocumentSceneViewer = lazy(() => import("./DocumentSceneViewer"));
const RevisionComparison = lazy(() => import('./RevisionComparison'));

interface MechanicalWorkspaceProps {
  onExpand?: () => void;
  enlarged?: boolean;
  onEdit?: () => void;
  onRetryView?: () => void;
  quickExport?: QuickExportTarget;
  onFrame?:FrameObserver;
  onPreviewError?:(failed:boolean)=>void;
  previous?:boolean;
  frameState?: "empty" | "current" | "stale";
  links?:FeatureLinks;
  viewedMeshUrl?: string;
  identity?: DocumentViewIdentity | null;
  selectedId?: string | null;
  onSelect?: (id: string) => void; onSelectTopology?: (id: string, selector: NonNullable<SelectionContext["topology_selector"]>) => void;
  onOpenProperties?: () => void;
  selectionLabel?: string;
  onCommitted?: () => void;
  onCandidate?: () => void;
  viewError?: string;
  nativeDocumentId?: string; nativeDocument?: CloudDocument | null; savedDocument?: CloudDocument | null;
  waitingForSave?:boolean;taskLabel?:string;taskPhase?:string;hasParameters?:boolean;
  result: GenerationResult | null;
  isGenerating: boolean;
  currentStep: StepUpdate | null;
  onBack: () => void;
  onProperties: () => void;
  onAgent: () => void;
  onInspector?: () => void;
}

export default function MechanicalWorkspace({
  previous, frameState, quickExport, onFrame, onPreviewError, onRetryView, links,
  viewedMeshUrl,
  identity,
  selectedId,
  onSelect, onSelectTopology, onOpenProperties, selectionLabel,
  onCommitted,
  onCandidate,
  viewError,
  nativeDocumentId, nativeDocument, savedDocument,
  result,
  isGenerating,
  waitingForSave,taskLabel,taskPhase,hasParameters=true,
  onBack, onExpand, enlarged, onEdit,
}: MechanicalWorkspaceProps) {
  const { translate } = useI18n();
  const [viewerKey, setViewerKey] = useState(0);
  const [compare,setCompare]=useState(false);
  const [selectionDetails, setSelectionDetails] = useState(false);
  const stlUrl = viewedMeshUrl || result?.files?.stl || null;
  const svgUrl = result?.files?.svg || null;
  const is2D = Boolean(svgUrl && !stlUrl);
  const files = Object.entries(result?.files || {});
  const activeUrl = stlUrl || svgUrl || files[0]?.[1] || "";
  const activeFilename = nativeDocumentId ? "原生 CAD 模型" : activeUrl ? "几何预览" : "等待生成";


  let previewTitle = "模型预览";
  if (previous) previewTitle = "上一版";
  else if (identity?.mode === "history") previewTitle = "历史版本";
  else if (identity?.mode === "candidate" || (!identity && taskPhase === "candidate")) previewTitle = "候选模型";
  else if (identity?.mode === "committed" || taskPhase === "saved") previewTitle = "已保存模型";

  // Only advance the visible label when the renderer acknowledges the requested frame.
  const [lastTitle, setLastTitle] = useState(previewTitle);
  const staleFrame = frameState === "stale";
  if (frameState === "current" && lastTitle !== previewTitle) setLastTitle(previewTitle);
  const displayedTitle = staleFrame ? lastTitle : previewTitle;
  const toggleLabel = enlarged ? "收起模型" : "展开模型";
  return (
    <section className="ww-viewer-shell" data-inline={Boolean(onExpand)} aria-label={onExpand ? "对话中的模型预览" : "模型工作区"}>
      {onExpand ? <header className="ww-inline-model-title">
        <Icon name="box" size={18} /><strong>{displayedTitle}</strong>
        {identity && (previous || identity.mode !== "committed" && (savedDocument?.fcstd || savedDocument?.mesh)) && onCommitted &&
          <button type="button" className="ww-inline-model-action ww-choose-view" onClick={onCommitted}>
            {previous ? "查看上一版" : "查看已保存版本"}</button>}
        {onCandidate && identity ? <button type="button" className="ww-inline-model-action ww-choose-view" onClick={onCandidate}>预览候选变更</button> : null}
        <button type="button" className="ww-inline-model-action ww-expand-model" onClick={onExpand} aria-label={toggleLabel} title={toggleLabel}>
          <Icon name={enlarged ? "x" : "expand"} size={16}/><span>{toggleLabel}</span>
        </button>
        {enlarged && onEdit && <button type="button" className="ww-inline-model-action ww-edit-model" onClick={onEdit}
          aria-label="进入工程编辑" title="进入工程编辑"><Icon name="compose" size={16}/><span>工程编辑</span></button>}
        {quickExport && <QuickExportMenu key={quickExport.scope} target={quickExport}/>}
      </header> : <header className="ww-viewer-toolbar">
        <button aria-label="打开项目流程" className="workspace-icon-button shrink-0" onClick={onBack} title="项目流程" type="button"><Icon name="clock" size={15} /></button>
        <div className="ww-viewer-title"><strong>模型</strong><span>{activeFilename}</span></div>
        <div className="ml-auto flex shrink-0 items-center gap-1">
          <span className="ww-viewer-hint hidden 2xl:inline">拖动旋转 · 滚轮缩放 · 右键平移</span>
          <button aria-label="适应视图" className="workspace-icon-button" onClick={() => setViewerKey((key) => key + 1)} title="适应视图" type="button"><Icon name="rotate" size={14} /></button>
        </div>
      </header>}
      <div className="ww-viewport-meta">
          {identity && identity.mode !== "committed" && onCommitted ? <button className="workspace-button" type="button" onClick={onCommitted}>查看已提交版本</button> : null}
          {onCandidate ? <button className="workspace-button" type="button" onClick={onCandidate}>预览候选变更</button> : null}
          {nativeDocumentId && savedDocument?.fcstd && identity && identity.viewedRevisionId!==identity.headRevisionId ? <button className="workspace-button" type="button" onClick={()=>setCompare(true)}>图形对比保存基线</button> : null}
          {identity ? <span data-testid="view-identity" data-revision={identity.viewedRevisionId} data-mode={identity.mode} className="workspace-chip bg-white">{result?.success || hasParameters ? identity.mode === "committed" ? `已保存修订${identity.viewedRevisionNumber === undefined ? "" : ` #${identity.viewedRevisionNumber}`} · ${identity.viewedRevisionId.slice(0, 8)}` : identity.mode === "candidate" ? waitingForSave ? "AI 候选 · 等待保存" : "AI 候选 · 待确认" : "历史版本 · 只读" : "空文档，尚无模型"}</span> : null}
          <details className="ww-version-source"><summary>版本来源</summary><div><p>{viewLabel(identity || null)}</p><p>任务：<span data-i18n-skip>{result?.request_id || "—"}</span></p></div></details>
          {result?.validation?.is_watertight ? <span className="workspace-chip bg-white text-emerald-700">已闭合</span> : null}
        </div>
      {nativeDocument && onSelect ? <details className="ww-model-tree-shelf"><summary>模型结构</summary><ModelTree document={nativeDocument} selectedId={selectedId} onSelect={onSelect} /></details> : null}
      <div className="ww-viewer-canvas">
        {staleFrame && !viewError && !nativeDocumentId && <p role="status" className="ww-frame-status">所选版本尚未显示</p>}
        {viewError ? <p role="alert" className="absolute inset-x-4 bottom-12 z-20 rounded bg-red-50 p-3 text-red-700">{viewError} <button type="button" onClick={onRetryView}>重新加载版本</button></p> : null}
        <div className="absolute inset-0 min-h-0 min-w-0">
          {is2D ? (
            <Viewer2D key={svgUrl} svgUrl={svgUrl} fitRequest={viewerKey} />
          ) : (
            <Suspense fallback={<div className="grid h-full place-items-center type-body text-[var(--muted)]">{String.fromCharCode(0x6b63, 0x5728, 0x52a0, 0x8f7d, 0x20, 0x33, 0x44, 0x20, 0x6a21, 0x578b, 0x2e, 0x2e, 0x2e)}</div>}>
              {nativeDocumentId && identity ? <DocumentSceneViewer onPreviewError={onPreviewError} inline={!!onExpand} onFrame={onFrame} hovered={links?.active} hoveredSize={links?.features.find(f=>f.id===links.active)?.size} highlight={links?.highlight} nativeDocument={nativeDocument} onSelectTopology={onSelectTopology} key={nativeDocumentId} fitRequest={viewerKey} onOpenProperties={onOpenProperties} documentId={nativeDocumentId} revisionId={identity.viewedRevisionId} selectedId={selectedId} onSelect={onSelect} />
                : <Viewer3D onPreviewError={onPreviewError} inline={!!onExpand} onFrame={onFrame} fitRequest={viewerKey} stlUrl={stlUrl} />}
            </Suspense>
          )}
        </div>

      </div>
      <footer className="ww-viewer-statusbar">
        {selectionLabel ? <button data-testid="viewport-selection" className="ww-selection-details" title={selectionLabel} aria-label={`${translate('查看完整特征名称')}：${selectionLabel}`} aria-haspopup="dialog" onClick={() => setSelectionDetails(true)} type="button">已选中：{selectionLabel}</button> : null}
        <span>{is2D ? "SVG 预览" : nativeDocumentId ? "部件场景" : "STL 预览"}</span>
        <span>{files.length ? `${files.length} 个工程文件` : "尚无工程文件"}</span>
        <span className="ml-auto" data-testid="viewer-task-state" data-task-phase={taskPhase}>{taskLabel || (result?.validation?.is_watertight ? "模型已闭合" : result?.success ? "模型已生成" : isGenerating ? "正在生成" : "等待任务")}</span>
      </footer>
      <WorkspaceDialog open={selectionDetails && Boolean(selectionLabel)} title="已选中特征" onClose={() => setSelectionDetails(false)}><p className="p-4 break-words" data-i18n-skip>{selectionLabel}</p></WorkspaceDialog>
      {nativeDocumentId && savedDocument?.fcstd && identity ? <WorkspaceDialog open={compare} title="修订图形对比" onClose={()=>setCompare(false)}><Suspense fallback={<p role="status">正在加载修订对比</p>}><RevisionComparison documentId={nativeDocumentId} leftRevision={identity.headRevisionId} rightRevision={identity.viewedRevisionId}/></Suspense></WorkspaceDialog> : null}
    </section>
  );
}
