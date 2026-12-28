import { linkedFeatures, matchesFrame, quickFiles, type RenderedFrame } from "../../adapters/previewExport";
import { RequirementSummary } from "../agent/RequirementCard";
import type { InspectorTab } from "./WorkspaceInspector";
import type { RequirementBasis } from "../../types/requirements";
import { taskState } from "../../adapters/taskState";
import { getDurableChangeSet } from "../../services/clients/changes";
import { EngineeringApiError } from "../../services/clients/http";
import { retryDurableTask } from "../../services/clients/tasks";
import { buildTaskRetry, type RetryAnswer } from "../../adapters/taskRetry";
import { createPortal } from "react-dom";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { AuthUser } from "../../auth";
import EngineeringTasks from "./EngineeringTasks";
import type { EngineeringTaskSummary } from "../../types/engineeringTask";
import { adaptEngineeringProject } from "../../adapters/projectAdapter";
import {
  hydrateGenerationResult,
  resultMatchesSnapshot,
} from "../../adapters/resultSnapshotAdapter";
import { useWebSocket } from "../../hooks/useWebSocket";
import { useMutationReceipt } from "../../hooks/useMutationReceipt";
import { getModelSnapshot, listModelSnapshots } from "../../services/clients/revisions";
import { listEngineeringTasks } from "../../services/clients/engineering";
import { useSessionStore } from "../../stores/sessionStore";
import type {
  DesignAnalysis,
  ManufacturingProfile,
  ModelSnapshotDetail,
} from "../../types";
import type {
  DurableChangeSetDetail,
  EngineeringDomain,
  EngineeringStage,
} from "../../types/engineering";
import AgentPanel from "../agent/AgentPanel";
import ChangeSetDialog from "../changes/ChangeSetDialog";
import ExportDialog from "../export/ExportDialog";
import ParameterDrawer from "../parameters/ParameterDrawer";
import ProjectFlow from "../project/ProjectFlow";
import ProjectSidebar from "../project/ProjectSidebar";
import ProjectStart from "../project/ProjectStart";
import WorkspaceHeader from "../project/WorkspaceHeader";
import SettingsDrawer from "../SettingsDrawer";
import VersionHistoryPanel from "../VersionHistoryPanel";
import ValidationDialog from "../validation/ValidationDialog";
import MechanicalWorkspace from "../viewer/MechanicalWorkspace";
import { Icon } from "../ui/Icon";
import { LanguageSwitch } from "../../i18n/LanguageSwitch";
import { useI18n } from "../../i18n/I18nContext";
import WorkspaceShell from "./WorkspaceShell";
import WorkspaceInspector from "./WorkspaceInspector";
import CloudDocumentPanel from "./CloudDocumentPanel";
import { useCloudDocument } from "../../hooks/useCloudDocument";
import { upstreamParameters } from "../../adapters/documentAdapter";
import type { CloudDocument } from "../../types/document";
import { useDocumentView } from "../../hooks/useDocumentView";
import { viewLabel } from "../../adapters/documentView";
import { guardDraft, useDraftGuardStore } from "../../stores/draftGuard";

interface EngineeringWorkspaceProps {
  user: AuthUser;
  onLogout: () => void;
  onUserUpdate: (user: AuthUser) => void;
}

export default function EngineeringWorkspace({ user, onLogout, onUserUpdate }: EngineeringWorkspaceProps) {
  const { translate } = useI18n();
  const ownerId = useSessionStore((state) => state.ownerId);
  const bindOwner = useSessionStore((state) => state.bindOwner);
  const sessionId = useSessionStore((state) => state.sessionId);
  const panel = useSessionStore((state) => state.getActivePanel());
  const cloud = useCloudDocument(panel.durable?.branchId || null);
  const task = useMemo(() => taskState(panel,cloud.document), [panel, cloud.document]);
  const onDocumentSubmitted = (id: string, document: CloudDocument) => {
    const current = useSessionStore.getState();
    if (current.ownerId !== ownerId || current.sessionId !== sessionId) return;
    useSessionStore.getState().setDurableWorkflowStarted({ workflow_run_id: id,
      project_id: document.project_id, branch_id: document.active_branch_id,
      expected_base_revision_id: document.head_revision_id, panel_id: panel.id, status: "pending" }, panel.id);
  };
  const applyDurableChangeSet = useSessionStore(
    (state) => state.applyDurableChangeSet,
  );
  const addPanel = useSessionStore((state) => state.addPanel);
  const { connectionState, sendMessage, executeCode, restoreRevision, resumeRun, modifyPart, modifyParameters, cancelGeneration, cancelPending, reconnect, streamNotice, pendingRequest, retryPendingSubmission } = useWebSocket();
  const [snapshotEvidence, setSnapshotEvidence] = useState<ModelSnapshotDetail | null>(null);
  const [analysisByRequest, setAnalysisByRequest] = useState<Record<string, DesignAnalysis>>({});
  const hydratedPanel = useMemo(() => {
    if (!panel.result || !snapshotEvidence) return panel;
    const result = hydrateGenerationResult(panel.result, snapshotEvidence);
    return result === panel.result ? panel : { ...panel, result };
  }, [panel, snapshotEvidence]);
  const scope = [panel.id,task.taskId || task.status || "legacy"].join(":");
  const documentView = useDocumentView(cloud.document, cloud.connected, hydratedPanel.result, task.changeStatus,scope,
    {taskId:task.taskId, status:task.status, changeSetId:task.changeSetId,
      snapshot:task.snapshot,candidateRevisionId:task.snapshot?.change_set?.candidate_revision_id});
  const viewedResult = panel.durable?.branchId ? documentView.result : hydratedPanel.result;
  const viewedPanel = useMemo(() => ({ ...hydratedPanel, result: viewedResult }), [hydratedPanel, viewedResult]);
  const activeAnalysis = viewedResult?.request_id
    ? analysisByRequest[viewedResult.request_id] || null
    : null;
  const [viewSelection, setViewSelection] = useState<{ revision: string; id: string | null } | null>(null);
  const viewIsCommitted = !documentView.identity || documentView.identity.mode === "committed";
  const viewedSelectedId = viewIsCommitted ? cloud.selectedId : viewSelection?.revision === documentView.identity?.viewedRevisionId ? viewSelection?.id || null : null;
  const [selectionSource, setSelectionSource] = useState<{id:string; documentId:string; source:"viewport"|"tree"} | null>(null);
  const selectViewedFeature = (id: string | null) => {
    if (id) setSelectionSource({id,documentId:documentView.identity?.documentId || "",source:"tree"});
    if (viewIsCommitted) cloud.select(id);
    else if (documentView.identity) guardDraft(() => setViewSelection({ revision: documentView.identity!.viewedRevisionId, id }));
  };
  const retryInFlight = useRef(new Set<string>());
  const [retryPanels, setRetryPanels] = useState<ReadonlySet<string>>(new Set());
  const retryPending = retryPanels.has(panel.id);
  const viewedCloud = { ...cloud, document: retryPending && documentView.document
    ? { ...documentView.document, can_edit:false, can_commit:false, can_rollback:false } : documentView.document, selectedId: viewedSelectedId, select: selectViewedFeature,
    error: documentView.error || cloud.error };
  const currentResultVisible = !documentView.identity || hydratedPanel.result?.revision_id === documentView.identity.viewedRevisionId;
  const viewedArtifacts = currentResultVisible ? panel.artifactUpdates : [];
  const viewedAgent = currentResultVisible ? panel.durable?.agent : null;
  const draftCount = useDraftGuardStore(state => Object.keys(state.drafts).length);
  const [continuation, setContinuation] = useState<{ panelId: string; candidateRevisionId: string; baseRevisionId: string; baseStateVersion: number } | null>(null);
  const continuationSource = continuation?.panelId === panel.id ? continuation : null;
  const agentBlockedReason = retryPending ? "正在确认重试请求…"
    : cloud.selectionStale && !continuationSource ? "选区已失效，请在当前版本重新选择目标或明确清除选区。"
    : continuationSource && (continuationSource.baseRevisionId !== cloud.document?.head_revision_id || continuationSource.baseStateVersion !== cloud.document?.state_version) ? '候选的原始保存基线已变化，请取消续改并重新核对范围。'
    : task.phase === "candidate" && documentView.identity?.mode !== "history" ? task.waitingForSave ? "候选已接受，请继续保存同一版本。" : "在候选审阅中可以保存版本或提出修改。"
    : !viewIsCommitted ? "请先返回已提交版本，再请求 AI 继续修改。"
    : pendingRequest ? "正在确认原请求是否受理，请先查询原请求状态。"
    : draftCount ? "请先提交或放弃手动编辑草稿，再让 AI 修改。"
      : panel.durable?.branchId && !cloud.connected ? "正在同步已提交文档，连接恢复后可继续修改。" : undefined;
  const selectedFeature = cloud.selectionContext ? cloud.document?.features.find(f => f.id === cloud.selectionContext?.feature_ids[0]) : null;
  const selectedFromViewport = selectionSource?.id === viewedSelectedId && selectionSource?.documentId === documentView.identity?.documentId && selectionSource?.source === "viewport";
  const topology = cloud.selectionContext?.topology_selector;
  const selectionKind = topology
    ? `${translate(topology.subelement_kind === "face" ? "面" : "圆边")} ${topology.schema_version === "topology-selector.v2" ? topology.reference_id.slice(0,10) : topology.axis + "/" + topology.extreme}`
    : translate(selectedFromViewport ? "整个部件（显示特征）" : selectedFeature?.type === "PartDesign::Hole" ? "孔特征" : "特征");
  const selectionLabel = continuationSource ? `${translate('续改候选')} ${continuationSource.candidateRevisionId.slice(0,8)} · ${translate('原保存基线')} ${continuationSource.baseRevisionId.slice(0,8)}` : cloud.selectionStale ? "原选区已失效" : selectedFeature && cloud.selectionContext ? `${selectionKind}：${selectedFeature.label} · ${selectedFeature.type} · ${translate('修订')} ${cloud.selectionContext.revision_id.slice(0, 8)}` : undefined;
  const sendSelectedMessage = (text: string, basis: RequirementBasis | undefined, upstreamId: string | undefined, acceptanceEnabled: boolean) => {
    if (agentBlockedReason || retryInFlight.current.has(panel.id)) return false;
    if (continuationSource && (continuationSource.baseRevisionId !== cloud.document?.head_revision_id || continuationSource.baseStateVersion !== cloud.document?.state_version)) return false;
    const selected = continuationSource ? undefined : cloud.selectionContext;
    const scope = selected && upstreamId ? {...selected, upstream_parameter_id: upstreamId} : selected;
    const sent = sendMessage(text, {acceptanceEnabled, selectionContext: scope, requirementBasis: basis,
      sourceCandidateRevisionId: continuationSource?.candidateRevisionId});
    if (sent) setContinuation(null);
    return sent;
  };
  const [engineeringSnapshot, setEngineeringSnapshot] = useState<{documentId:string;tasks:EngineeringTaskSummary[];error?:string} | null>(null);
  const onEngineeringTasksChange = useCallback((documentId:string,tasks:EngineeringTaskSummary[]) => {
    setEngineeringSnapshot({documentId,tasks});
  }, []);
  const engineeringDocumentId = cloud.document?.document_id;
  const engineeringRevisionId = cloud.document?.head_revision_id;
  useEffect(() => {
    if (!engineeringDocumentId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      let delay = 10000;
      try {
        const tasks = await listEngineeringTasks(engineeringDocumentId, controller.signal);
        if (controller.signal.aborted) return;
        setEngineeringSnapshot({documentId:engineeringDocumentId,tasks});
        if (tasks.some(task => ["pending","planning","running","cancelling"].includes(task.status))) delay = 2000;
      } catch (error) {
        if (controller.signal.aborted) return;
        setEngineeringSnapshot({documentId:engineeringDocumentId,tasks:[],
          error:error instanceof Error ? error.message : "工程任务读取失败"});
      }
      timer = setTimeout(() => void poll(), delay);
    };
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [engineeringDocumentId, engineeringRevisionId]);
  const model = useMemo(
    () => adaptEngineeringProject(sessionId, viewedPanel, activeAnalysis, documentView.document,
      engineeringSnapshot?.documentId === cloud.document?.document_id ? engineeringSnapshot?.tasks : [],
      {pending:engineeringSnapshot?.documentId !== cloud.document?.document_id,
        error:engineeringSnapshot?.documentId === cloud.document?.document_id ? engineeringSnapshot?.error : undefined}, task),
    [activeAnalysis, viewedPanel, sessionId, cloud.document, documentView.document, engineeringSnapshot, task],
  );
  const cloudView = !!panel.durable?.branchId;
  const exportPermission = cloudView ? documentView.document?.can_export === true && cloud.connected : undefined;
  const canExport = (exportPermission ?? true) && model.exports.some(item=>item.status==="available");
  const canControlTask = !!task.taskId && !retryPending && (!cloudView ||
    (cloud.connected && cloud.document?.can_edit === true && cloud.document.document_id === panel.durable?.branchId));
  const canEdit = !retryPending && (!cloudView || (viewIsCommitted && cloud.connected && cloud.document?.can_edit === true));
  const hasProject = panel.messages.length > 0 || panel.result !== null || panel.isGenerating;
  const [view, setView] = useState<EngineeringDomain>("mechanical");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [agentCollapsed, setAgentCollapsed] = useState(false);
  const [drawerSelection, setDrawerSelection] = useState<{panelId:string;kind:"properties"|"checks"|"versions"|"export"|"tools"}|null>(null);
  const drawer = drawerSelection?.panelId === panel.id ? drawerSelection.kind : null;
  const openDrawer = (kind: NonNullable<typeof drawer>) => { setDrawerSelection({panelId:panel.id,kind}); };
  const closeDrawer = () => { setDrawerSelection(null); setAgentCollapsed(false); };
  const inspectorCollapsed = drawer === null;
  const [inspectorSelection,setInspectorSelection]=useState<{panelId:string;tab:InspectorTab} | null>(null);
  const inspectorTab=inspectorSelection?.panelId===panel.id ? inspectorSelection.tab : documentView.document?.fcstd ? "document" : "requirements";
  const selectInspectorTab=(tab:InspectorTab)=> {
    if (tab !== inspectorTab) guardDraft(() => setInspectorSelection({panelId:panel.id,tab}));
  };

  const [mobileSidebar, setMobileSidebar] = useState(false);
  const openSidebar = () => { setSidebarCollapsed(false); setMobileSidebar(true); };
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [expandedPanel, setExpandedPanel] = useState<string | null>(null);
  // Let the same renderer, camera and LOD move between the chat and full workspace.
  const [modelHost] = useState(() => {
    const host = document.createElement("div");
    host.className = "ww-model-host";
    return host;
  });
  const attachModel = useCallback((slot: HTMLDivElement | null) => {
    if (slot) slot.appendChild(modelHost);
  }, [modelHost]);
  const modelOpen = expandedPanel === panel.id;
  const [frame,setFrame] = useState<RenderedFrame | null>(null);
  const {identity} = documentView;
  const meshUrl = documentView.document?.mesh?.url || viewedResult?.files?.stl;
  const previewKey = JSON.stringify([scope,identity?.documentId,identity?.viewedRevisionId,meshUrl]);
  const [failedPreview,setFailedPreview] = useState<string | null>(null);
  const onPreviewError = useCallback((failed:boolean) => {
    setFailedPreview(failed ? previewKey : null);
  },[previewKey]);
  const previewFailed = failedPreview === previewKey;
  const frameMatches = !previewFailed && matchesFrame(frame,identity,meshUrl);
  const retainedMesh = !documentView.document && identity && identity.documentId === cloud.document?.document_id
    && frame?.kind === "stl" && (frame.url === cloud.document.mesh?.url ||
      frame.url.startsWith("/api/documents/" + identity.documentId + "/artifacts/")) ? frame.url : undefined;
  const hasPreview = Boolean(documentView.document?.fcstd || documentView.document?.mesh?.url
    || retainedMesh || (!documentView.document && identity && cloud.document?.fcstd)
    || viewedResult?.files?.stl || viewedResult?.files?.svg);
  const conversationOnly = view === "mechanical" && !drawer && !modelOpen;
  const [focusPanel, setFocusPanel] = useState<string | null>(null);
  const focusDialog = useRef<HTMLDialogElement>(null);
  const enlarged = focusPanel === panel.id && conversationOnly && hasPreview;
  // Move the host, not the React tree. Keep a placeholder in the thread for scroll anchoring.
  useLayoutEffect(() => {
    const dialog = focusDialog.current;
    const slot = modelHost.parentElement;
    if (!enlarged || !dialog || !slot) return;
    dialog.appendChild(modelHost);
    dialog.showModal();
    return () => {
      dialog.close();
      if (modelHost.parentElement === dialog) slot.appendChild(modelHost);
      // Native close restores focus before React has put the preview back.
      queueMicrotask(() => {
        if (dialog.open || !slot.isConnected || !slot.contains(modelHost)) return;
        modelHost.querySelector<HTMLButtonElement>(".ww-expand-model")?.focus({preventScroll:true});
      });
    };
  }, [enlarged, modelHost]);
  if (focusPanel && !enlarged) setFocusPanel(null);
  const resultRevision = task.snapshot?.change_set?.candidate_revision_id || panel.result?.revision_id;
  const previous = !documentView.explicit && identity?.mode === "committed" && (
    task.running || task.phase === "candidate" || task.canRecover || task.missingResult ||
    task.closedChange || task.status === "waiting_confirmation" || task.status === "unconfirmed" ||
    (task.phase === "saved" && !!resultRevision && resultRevision !== identity.viewedRevisionId)
  );
  const files = quickFiles(model.exports,viewedResult,identity);
  const staleHead = identity?.mode === "committed" && cloud.document?.revision_id !== identity.viewedRevisionId;
  const unavailable = documentView.error ? "版本加载失败" :
    cloudView && !cloud.connected ? "等待文档重新连接" : documentView.loading ? "正在读取版本" :
    !exportPermission ? "暂无导出权限" : previous ? "请先查看上一版" :
    previewFailed ? "模型预览加载失败" : !frameMatches || staleHead ? "等待模型画面同步" : "";
  const exportScope = JSON.stringify([scope,task.phase,task.changeStatus,identity?.documentId,identity?.viewedRevisionId,
    identity?.mode,viewedResult?.request_id,meshUrl,exportPermission,unavailable,files.map(f=>[f.id,f.url])]);
  // Legacy file ownership alone does not grant project export permission.
  // Unverified requests keep the existing header drawer only.
  const quickExport = identity ? {scope:exportScope,files,canExport:exportPermission,unavailable} : undefined;
  const [hoveredFeatureId,highlight] = useState<string|null>(null);
  const features = conversationOnly && frameMatches && !staleHead && !documentView.error && task.phase === "saved" && identity?.mode==="committed"
      && resultRevision === identity.viewedRevisionId && documentView.document?.revision_id === resultRevision
    ? linkedFeatures(documentView.document.features,frame) : [];
  const links = features.length ? {
    features,active:hoveredFeatureId,
    highlight:(id:string|null)=>highlight(features.some(f=>f.id===id) ? id : null),
  } : undefined;
  const hoverScope = [scope,identity?.viewedRevisionId,frameMatches,conversationOnly].join(":");
  const [lastHoverScope,setLastHoverScope] = useState(hoverScope);
  if (lastHoverScope !== hoverScope) {
    setLastHoverScope(hoverScope);
    highlight(null);
  }
  useEffect(()=>{
    if (!hoveredFeatureId) return;
    const clear = (event:KeyboardEvent) => { if(event.key==="Escape") highlight(null); };
    window.addEventListener("keydown",clear);
    return ()=>window.removeEventListener("keydown",clear);
  },[hoveredFeatureId]);
  const openModel = () => {
    setFocusPanel(null);
    setView("mechanical");
    setDrawerSelection(null);
    setExpandedPanel(panel.id);
  };
  const [agentSuggestion, setAgentSuggestion] = useState<{
    contextKey: string;
    prompt: string;
    sequence: number;
  } | null>(null);
  const agentContextKey = `${ownerId}:${sessionId}:${panel.id}`;
  const activeSuggestion = agentSuggestion?.contextKey === agentContextKey ? agentSuggestion : null;
  const agentPrompt = activeSuggestion?.prompt || "";
  // Component-local drafts and confirmations must not survive a panel switch.
  // A new explicit suggestion remounts the mobile composer as well as the drawer.
  const agentKey = `${agentContextKey}:${activeSuggestion?.sequence || 0}`;
  // A choice belongs to this composer and source task only. All retry
  // entry points read it before submitting, including the checks drawer.
  const acceptanceKey = JSON.stringify([agentKey, task.taskId]);
  const [acceptanceFor, setAcceptanceFor] = useState<string | null>(null);
  const acceptanceEnabled = acceptanceFor === acceptanceKey;
  if (acceptanceFor !== null && !acceptanceEnabled) setAcceptanceFor(null);
  const parametersOpen = drawer === "properties" && !documentView.document?.fcstd;
  const checksOpen = drawer === "checks";
  const setChecksOpen = (open:boolean) => open ? openDrawer("checks") : closeDrawer();
  const [changesOpen, setChangesOpen] = useState(false);
  const [reviewTarget, setReviewTarget] = useState<{panelId: string; changeId: string; note?: string} | null>(null);
  const selectedReview = reviewTarget?.panelId === panel.id ? reviewTarget : null;
  const reviewChangeId = selectedReview?.changeId || panel.durable?.changeSetId;
  const openReview = (changeId?: string | null, note?: string) => {
    setReviewTarget(changeId ? {panelId: panel.id, changeId, note} : null);
    setChangesOpen(true);
  };
  const closeReview = () => { setChangesOpen(false); setReviewTarget(null); };
  const canDraftReview = task.phase === "candidate" && task.changeStatus === "pending_review" && !!task.changeSetId
    && (!panel.durable?.branchId || (documentView.identity?.mode === "candidate"
      && documentView.identity.viewedRevisionId === (task.snapshot?.change_set?.candidate_revision_id || panel.result?.revision_id)))
    && (cloud.document?.can_review ?? canEdit) && !draftCount && !pendingRequest;
  const exportOpen = drawer === "export";
  const setExportOpen = (open:boolean) => open ? openDrawer("export") : closeDrawer();

  useEffect(() => {
    bindOwner(user.id);
  }, [bindOwner, user.id]);

  useEffect(() => {
    let cancelled = false;
    let retryTimer: number | null = null;
    const result = panel.result;

    if (!result?.success || panel.isGenerating) return undefined;
    if (result.snapshot_id && result.parameters?.length) return undefined;

    const loadEvidence = async (attempt: number) => {
      try {
        const snapshots = await listModelSnapshots(panel.id);
        for (const summary of snapshots.slice(0, 6)) {
          const detail = await getModelSnapshot(summary.id);
          if (resultMatchesSnapshot(result, detail)) {
            if (!cancelled) setSnapshotEvidence(detail);
            return;
          }
        }
      } catch {
        // VersionHistoryPanel remains the explicit retry surface if the
        // history service is temporarily unavailable.
      }

      if (!cancelled && attempt < 2) {
        retryTimer = window.setTimeout(
          () => void loadEvidence(attempt + 1),
          500 * 2 ** attempt,
        );
      }
    };

    retryTimer = window.setTimeout(() => void loadEvidence(0), 0);
    return () => {
      cancelled = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
    };
  }, [
    panel.id,
    panel.isGenerating,
    panel.result,
  ]);

  const startProject = (prompt: string, profile: ManufacturingProfile | null, basis: RequirementBasis | undefined, acceptanceEnabled: boolean) => {
    if (!sendMessage(prompt, {acceptanceEnabled, manufacturingProfile: profile, requirementBasis: basis})) return false;
    setAcceptanceFor(null);
    useSessionStore.getState().beginGeneration(undefined,basis);
    useSessionStore.getState().addMessage({ role: "user", content: prompt });
    setView("mechanical"); setAgentCollapsed(false); setExpandedPanel(null);
    return true;
  };

  const navigate = (next: string) => guardDraft(() => {
    setView(next as EngineeringDomain);
    setExpandedPanel(null);
    setDrawerSelection(null);
    setAgentCollapsed(false);
  });
  const createProject = () => {
    guardDraft(() => { addPanel(); setView("mechanical"); });
  };
  const openStage = (stage: EngineeringStage) => {
    if (!stage.available) return;
    if (stage.id === "requirements") {
      if (model.result?.design_brief && task.phase !== "needs_input") setChecksOpen(true);
      else askAgent();
      return;
    }
    if (stage.id === "manufacturing") { setChecksOpen(true); return; }
    if (stage.id === "release") { setExportOpen(true); return; }
    if (stage.domain === "mechanical") openModel();
    else if (stage.domain) setView(stage.domain);
  };
  const askAgent = (prompt = "") => {
    setFocusPanel(null);
    closeDrawer();
    if (prompt) {
      setAgentSuggestion((previous) => ({
        contextKey: agentContextKey,
        prompt,
        sequence: (previous?.sequence || 0) + 1,
      }));
    }
    setAgentCollapsed(false);
    setView("mechanical");
    setExpandedPanel(null);
  };

  useEffect(() => {
    if (!modelOpen || drawer) return;
    const closePreview = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented && !document.querySelector('[aria-modal="true"], [data-menu-open="true"]')) setExpandedPanel(null);
    };
    window.addEventListener("keydown", closePreview);
    return () => window.removeEventListener("keydown", closePreview);
  }, [modelOpen, drawer]);
  const executeWithProgress = (code: string) => {
    if (!executeCode(code)) return false;
    useSessionStore.getState().beginGeneration("\u6b63\u5728\u91cd\u65b0\u8ba1\u7b97\u6a21\u578b");
    return true;
  };
  const modifyParametersWithProgress = (
    updates: { parameter_id: string; value: number }[],
  ) => {
    if (!modifyParameters(
      updates,
      model.result?.parameter_state_sha256,
    )) return false;
    useSessionStore.getState().beginGeneration("正在更新 FreeCAD 参数");
    return true;
  };
  const syncDurableChangeSet = useCallback(
    (detail: DurableChangeSetDetail) => {
      const current = useSessionStore.getState();
      if (current.ownerId !== ownerId || current.sessionId !== sessionId) return;
      applyDurableChangeSet(detail, panel.id);
    },
    [applyDurableChangeSet, ownerId, sessionId, panel.id],
  );
  // The task socket closes at execution completion. Reviews can still advance
  // in a second tab, including a rollback after the initial commit.
  const [reviewIssue, setReviewIssue] = useState<string | null>(null);
  const reviewDocument = cloud.document?.document_id;
  const head = cloud.document?.head_revision_id;
  const generation = cloud.document?.state_version;
  const project = cloud.document?.project_id;
  useEffect(() => {
    const change = task.changeSetId;
    if (!cloud.connected || !reviewDocument || !change || !task.taskId || task.status !== "succeeded" || task.closedChange) return;
    const active = task.changeStatus === "pending_review" || task.changeStatus === "accepted";
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const verify = async () => {
      try {
        const detail = await getDurableChangeSet(change, AbortSignal.any([controller.signal,AbortSignal.timeout(12000)]));
        if (controller.signal.aborted) return;
        if (detail.source_workflow_run_id !== task.taskId || detail.branch_id !== reviewDocument ||
            detail.project_id !== project || (resultRevision && detail.candidate_revision_id !== resultRevision)) {
          throw new Error("变更与当前任务不匹配");
        }
        setReviewIssue(null);
        if (detail.status !== task.changeStatus) syncDurableChangeSet(detail);
        if (active) timer = setTimeout(verify, 8000);
      } catch {
        if (!controller.signal.aborted) {
          setReviewIssue(change);
          timer = setTimeout(verify, 12000);
        }
      }
    };
    void verify();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [reviewDocument, project, head, generation, cloud.connected, resultRevision, task.changeSetId, task.taskId,
      task.status, task.closedChange, task.changeStatus, syncDurableChangeSet]);

  const resumeWithProgress = (runId: string) => {
    if (!resumeRun(runId)) return false;
    useSessionStore.getState().beginGeneration();
    return true;
  };

  const [conflict, setConflict] = useState<{taskId:string; state:"loading"|"ready"|"error"}>();
  const retryConflict = conflict?.taskId === task.taskId ? conflict : undefined;
  const [unconfirmedRetry, rememberRetry] = useMutationReceipt<{acceptanceEnabled:boolean}>(`task-retry:${task.taskId}`);
  const readRetryBase = async () => {
    const taskId = task.taskId;
    if (!taskId) return;
    setConflict({taskId,state:"loading"});
    try {
      const doc = await cloud.refresh?.();
      if (!doc || doc.document_id !== panel.durable?.branchId || doc.project_id !== panel.durable?.projectId)
        throw new Error("无法核对文档");
      setConflict(old => old?.taskId === taskId ? {taskId,state:"ready"} : old);
    } catch {
      setConflict(old => old?.taskId === taskId ? {taskId,state:"error"} : old);
    }
  };
  const retryTask = async (reply?:RetryAnswer) => {
    if (!task.taskId || !task.snapshot || !task.canRecover || task.recovery !== "retry" || !canControlTask || retryConflict)
      throw new Error("无法直接重试，请核对任务和文档权限。");
    if (pendingRequest || draftCount) throw new Error("请先核对未提交的操作或草稿。");
    const sourcePanel=panel.id;
    if (retryInFlight.current.has(sourcePanel)) throw new Error("正在提交重试请求");
    const request = buildTaskRetry(`${ownerId}:${task.taskId}:retry`, task.snapshot, acceptanceEnabled, reply);
    // Keep the choice until a definite receipt or rejection. A lost response
    // must not turn a second click after reload into a different submission.
    if (unconfirmedRetry && request.acceptance_enabled !== unconfirmedRetry.acceptanceEnabled) {
      throw new Error(unconfirmedRetry.acceptanceEnabled
        ? "上一次重试已开启验收，尚未收到回执。请开启验收后重试，以核对原任务。"
        : "上一次重试未开启验收，尚未收到回执。请关闭验收后重试，以核对原任务。");
    }
    if (request.acceptance_enabled !== undefined) rememberRetry({acceptanceEnabled:request.acceptance_enabled});
    retryInFlight.current.add(sourcePanel);
    setRetryPanels(new Set(retryInFlight.current));
    const receipt=await retryDurableTask(task.taskId, request)
      .catch(async (error:unknown) => {
        if (error instanceof EngineeringApiError && error.httpStatus && error.httpStatus < 500) rememberRetry(null);
        if (error instanceof EngineeringApiError && error.httpStatus === 409 && error.code === "retry_base_conflict") {
          await readRetryBase();
          throw new Error("原重试已停止，请核对当前版本后再提交。");
        }
        if (error instanceof TypeError || error instanceof DOMException) {
          throw new Error("暂未收到重试回执，请检查网络后重试。系统会沿用原请求标识。");
        }
        throw error;
      })
      .finally(()=>{
        retryInFlight.current.delete(sourcePanel);
        setRetryPanels(new Set(retryInFlight.current));
      });
    const current=useSessionStore.getState();
    if(current.ownerId!==ownerId || current.sessionId!==sessionId) return;
    const target=current.panels.find(p=>p.id===sourcePanel);
    if(!target || target.submissionPending || target.durable?.workflowRunId!==task.taskId) return;
    if (!receipt || !receipt.status || receipt.retry_of_workflow_run_id !== task.taskId || !receipt.workflow_run_id || receipt.workflow_run_id===task.taskId ||
        receipt.branch_id!==target.durable.branchId || receipt.project_id!==target.durable.projectId ||
        receipt.expected_base_revision_id !== (task.snapshot?.request_payload.expected_base_revision_id || target.durable.baseRevisionId)) {
      throw new Error("重试回执与当前项目不匹配，请刷新任务状态");
    }
    rememberRetry(null);
    if(current.activePanelId===sourcePanel) current.beginGeneration("正在恢复原需求并重试");
    current.setDurableWorkflowStarted({...receipt,panel_id:sourcePanel},sourcePanel);
  };
  const latestUserPrompt = panel.messages.filter((message) => message.role === "user").at(-1)?.content || "";
  const restoreSnapshot = (snapshot: ModelSnapshotDetail) => {
    const current = useSessionStore.getState();
    if (current.ownerId !== ownerId || current.sessionId !== sessionId || current.activePanelId !== panel.id) {
      throw new Error("面板已切换，请在当前面板重新选择历史版本");
    }
    if (retryInFlight.current.has(panel.id) || current.panels.find(p => p.id === panel.id)?.isGenerating) throw new Error("请先完成或取消当前任务，再恢复历史版本");
    if (snapshot.files?.fcstd || snapshot.result?.files?.fcstd) {
      if (!restoreRevision(snapshot.revision_id || snapshot.id)) return false;
      useSessionStore.getState().beginGeneration("正在准备历史原生版本恢复");
      return true;
    }
    if (!snapshot.code?.trim()) throw new Error("该历史版本没有可恢复的 FCStd 文件或源码");
    return executeWithProgress(snapshot.code);
  };
  const openParameters = () => { openDrawer("properties"); };
  const recoverTask = (target: string,featureId?:string) => {
    if (target === "properties") {documentView.showCommitted();if(featureId) cloud.select(featureId);openParameters();}
    else openDrawer("versions");
  };
  const viewKey = `${panel.id}:${documentView.identity?.mode}:${viewIsCommitted ? cloud.document?.document_id : documentView.identity?.viewedRevisionId}`;
  const showCandidate = () => {
    if (panel.result?.success && panel.result.revision_id) documentView.show("candidate", panel.result.revision_id, panel.result.change_set_id);
  };

  if (ownerId !== user.id) {
    return <div className="ww-auth-shell" role="status"><div className="ww-auth-status-card"><span className="ww-auth-spinner"/>正在恢复工程会话…</div></div>;
  }

  if (!hasProject) {
    return (
      <div className="h-[100dvh] min-w-[320px] overflow-hidden bg-white text-[var(--ink)]">
        <div className="ww-app-shell">
          <ProjectSidebar
            onNavigate={navigate}
            collapsed={sidebarCollapsed}
            mobileOpen={mobileSidebar}
            onCollapse={() => setSidebarCollapsed((value) => !value)}
            onLogout={onLogout}
            onMobileClose={() => setMobileSidebar(false)}
            onNewProject={createProject}
            onSettings={() => setSettingsOpen(true)}
            onUserUpdate={onUserUpdate}
            user={user}
          />
          <div className="ww-app-main">
            <header className="workspace-header ww-chat-header">
              <button aria-label="打开项目导航" className="workspace-icon-button xl:hidden" onClick={openSidebar} type="button"><Icon name="sidebar" size={17} /></button>
              <span className="workspace-header__title cursor-default">WordsWave</span>
              {connectionState === "connected" ? <span role="status" aria-label="实时任务连接正常" title="实时任务连接正常" className="ww-chat-connection">
                <span>已连接</span>
              </span> : null}
              <div className="workspace-header__actions">
                <button aria-label="设置" title="设置" className="workspace-icon-button" onClick={() => setSettingsOpen(true)} type="button"><Icon name="settings" size={16} /></button>
                <LanguageSwitch className="workspace-button ww-language-switch" />
              </div>
            </header>
            <ProjectStart key={panel.id} onReconnect={reconnect} embedded connectionState={connectionState} onOpenHistory={openSidebar} onStart={startProject} importContext={{sessionId,panelId:panel.id,onImported:receipt=>{
              const current=useSessionStore.getState();
              if (current.ownerId!==ownerId || current.sessionId!==sessionId) return;
              current.setDurableWorkflowStarted(receipt,panel.id);setView('mechanical');setAgentCollapsed(false);
            }}} />
          </div>
        </div>
        <SettingsDrawer onClose={() => setSettingsOpen(false)} open={settingsOpen} />
      </div>
    );
  }

  const versionHistory = (
    <VersionHistoryPanel
      key={`history:${panel.id}`}
      currentRevisionId={cloud.document?.head_revision_id}
      onView={(snapshot) => { if (snapshot.panel_id !== panel.id) return; documentView.show("history", snapshot.revision_id || snapshot.id); }}
      activeSnapshotId={model.result?.snapshot_id}
      currentParts={model.result?.assembly_parts || []}
      onModifyPart={viewIsCommitted && canEdit ? (name, instruction, partId) => modifyPart(name, instruction, partId, model.result) : undefined}
      onRestore={restoreSnapshot}
      panelId={panel.id}
      refreshKey={model.result?.snapshot_id}
    />
  );
  const documentSections = {
    sharingContent:<CloudDocumentPanel section="sharing" connection={viewedCloud} onSubmitted={onDocumentSubmitted} />,
    branchContent:<CloudDocumentPanel section="versions" connection={viewedCloud} onSubmitted={onDocumentSubmitted} />,
    engineeringContent:<CloudDocumentPanel section="engineering" connection={viewedCloud} onEngineeringTasksChange={onEngineeringTasksChange} />,
    requirementContent:<><div className="ww-inspector-section" data-testid="inspector-task-state" data-task-phase={task.phase}><h3>{task.label}</h3><p className="type-caption">{task.title}</p></div>
      <RequirementSummary objective={documentView.evidence?.objective || documentView.evidence?.snapshot?.prompt || task.objective}
        basis={documentView.evidence ? documentView.evidence.requirement_basis : panel.requirementBasis || task.snapshot?.request_payload.operation_context?.requirement_basis}
        profile={documentView.evidence?.manufacturing_profile || model.result?.manufacturing_profile || (!documentView.evidence ? task.snapshot?.request_payload.manufacturing_profile as ManufacturingProfile | undefined : undefined)} />
      <CloudDocumentPanel section="activity" connection={viewedCloud} onReview={openReview} /></>,
  };
  const inspector = (
    <WorkspaceInspector {...documentSections} showHeader={false} showTabs={drawer === "tools"} visible={drawer === "tools" || drawer === "versions" || drawer === "properties"} activeTab={drawer === "properties" ? "document" : drawer === "versions" ? "versions" : inspectorTab} onTabChange={selectInspectorTab}
      canExport={canExport} canEdit={canEdit}
      cloudDocument={<CloudDocumentPanel durable={panel.durable} section="features" key={viewKey} connection={viewedCloud} onEngineeringTasksChange={onEngineeringTasksChange} onSubmitted={onDocumentSubmitted} onReview={openReview} />}
      artifacts={viewedArtifacts}
      onCollapse={closeDrawer}
      onExport={() => setExportOpen(true)}
      onProperties={openParameters}
      parameters={model.parameters}
      projectId={panel.durable?.projectId}
      revisionId={model.result?.revision_id || panel.durable?.currentRevisionId}
      bom={viewedAgent?.bom}
      project={model.project}
      result={model.result}
      stages={model.stages}
      versionHistory={versionHistory}
      view="mechanical"
    />
  );

  const drawerContent = <div className="ww-drawer-content">
    <h2 className="ww-drawer-title">{drawer ? ({properties:"属性",checks:"检查",versions:"版本",export:"导出",tools:"更多工具"})[drawer] : ""}</h2>
    <div className="ww-drawer-task" data-testid="drawer-task-state" data-task-phase={task.phase}><strong>{task.label}</strong><span>{task.title}</span>{draftCount > 0 ? <small>我的未提交修改 · {draftCount} 处草稿</small> : null}</div>
    <div className="ww-drawer-host" hidden={!(drawer === "tools" || drawer === "versions" || drawer === "properties" && !parametersOpen)}>{inspector}</div>
      <ParameterDrawer embedded canEdit={canEdit && viewIsCommitted} isGenerating={task.running} key={`parameters:${model.result?.request_id || "empty"}`} onClose={closeDrawer} onExecute={executeWithProgress} onModifyParameters={modifyParametersWithProgress} open={parametersOpen} parameters={model.parameters} result={model.result} />
      <ValidationDialog embedded
        viewLabel={viewLabel(documentView.identity)}
        activeSnapshotId={model.result?.snapshot_id}
        activeRun={currentResultVisible ? panel.activeRun : null}
        analysis={activeAnalysis}
        artifacts={viewedArtifacts}
        durableAgent={viewedAgent}
        description={latestUserPrompt}
        isGenerating={panel.isGenerating}
        key={"validation:" + (documentView.identity?.viewedRevisionId || model.result?.request_id || "empty")}
        onAnalysis={(analysis) => {
          const requestId = model.result?.request_id;
          if (!requestId) return;
          setAnalysisByRequest((evidence) => ({
            ...evidence,
            [requestId]: analysis,
          }));
        }}
        onAskAgent={(prompt) => { setChecksOpen(false); askAgent(prompt); }}
        onClose={() => setChecksOpen(false)}
        onModifyPart={viewIsCommitted && canEdit ? (name, instruction, partId) => modifyPart(name, instruction, partId, model.result) : undefined}
        onRerunCode={viewIsCommitted ? () => model.result?.code ? executeWithProgress(model.result.code) : undefined : undefined}
        onRestore={restoreSnapshot}
        onResumeRun={viewIsCommitted ? resumeWithProgress : undefined}
        onRetryPrompt={viewIsCommitted ? () => latestUserPrompt ? startProject(latestUserPrompt, model.result?.manufacturing_profile || null,
          undefined, acceptanceEnabled) : false : undefined}
        open={checksOpen}
        panelId={panel.id}
        refreshKey={model.result?.snapshot_id}
        result={model.result}
        steps={currentResultVisible ? panel.stepHistory : []}
      />

      <ExportDialog embedded canExport={exportPermission ?? true} key={exportScope} viewLabel={viewLabel(documentView.identity)} jobs={model.exports} onClose={() => setExportOpen(false)} open={exportOpen} />
  </div>;

  const mechanical = <MechanicalWorkspace waitingForSave={task.waitingForSave} quickExport={quickExport} previous={!!previous} frameState={!frame ? "empty" : frameMatches ? "current" : "stale"}
          onRetryView={documentView.retry} onFrame={setFrame} onPreviewError={onPreviewError} links={links} onExpand={conversationOnly && hasPreview ? () => setFocusPanel(enlarged ? null : panel.id) : undefined}
          enlarged={enlarged} onEdit={() => guardDraft(openModel)} savedDocument={cloud.document} onSelectTopology={viewIsCommitted ? cloud.selectTopology : undefined} nativeDocument={documentView.document} nativeDocumentId={documentView.document?.fcstd ? documentView.document.document_id : !documentView.document && identity && cloud.document?.fcstd ? cloud.document.document_id : undefined} viewedMeshUrl={documentView.document?.mesh?.url || retainedMesh}
          identity={documentView.identity} selectedId={viewedSelectedId} selectionLabel={viewedSelectedId ? `${translate(selectedFromViewport ? '整个部件（显示特征）' : documentView.document?.features.find(f=>f.id===viewedSelectedId)?.type==='PartDesign::Hole' ? '孔特征' : '特征')}：${documentView.document?.features.find(f=>f.id===viewedSelectedId)?.label || ''}` : undefined}
          onSelect={id=>{selectViewedFeature(id);setSelectionSource({id,documentId:documentView.identity?.documentId || "",source:"viewport"});}} onOpenProperties={openParameters} onCommitted={documentView.showCommitted}
          onCandidate={task.phase==="candidate" && panel.result?.workflow_run_id === task.taskId && panel.result?.success && panel.result.revision_id && panel.result.revision_id !== documentView.identity?.viewedRevisionId && panel.result.revision_id !== cloud.document?.head_revision_id ? showCandidate : undefined}
          viewError={documentView.error} taskLabel={task.label} taskPhase={task.phase} hasParameters={Boolean(model.parameters.length || documentView.document?.fcstd)} currentStep={panel.currentStep} isGenerating={task.running} onAgent={() => askAgent()} onBack={() => navigate("overview")} onInspector={openParameters} onProperties={openParameters} result={model.result} />;

  return (
    <div className="h-[100dvh] min-w-[320px] overflow-hidden bg-white text-[var(--ink)]">
      <WorkspaceShell
        conversationOnly={conversationOnly}
        agent={<AgentPanel key={agentKey} acceptance={{enabled:acceptanceEnabled, onChange:enabled=>setAcceptanceFor(enabled ? acceptanceKey : null)}}
          links={links} onRetryView={documentView.retry} onReconnect={reconnect} cancelPending={cancelPending} streamNotice={streamNotice ||
          (reviewIssue && task.changeSetId === reviewIssue && !task.closedChange ? "审阅状态未能同步，正在重新核对" : "")} onNewTask={createProject} mainThread={conversationOnly} onReviewDraft={canDraftReview ? note => openReview(task.changeSetId, note) : undefined} modelArtifact={conversationOnly && hasPreview ? <div ref={attachModel} className="ww-model-slot" /> : null} viewError={conversationOnly && !hasPreview ? documentView.error : undefined} connection={connectionState} context={view} embedded document={cloud.document} isAdmin={user.is_admin} canModify={canEdit} canControlTask={canControlTask} canConfirm={cloud.document?.can_review === undefined ? canEdit : cloud.connected && cloud.document.can_review && !retryPending} onRetry={retryConflict || !task.snapshot ? undefined : retryTask} conflict={retryConflict?.state} onReadBase={readRetryBase} onRecover={recoverTask} onReview={() => openReview(task.changeSetId)} onCancel={cancelGeneration} onCollapse={() => setAgentCollapsed(true)} onPreview={() => { if (task.phase === "candidate") showCandidate(); else documentView.showCommitted(); openModel(); }} onSend={sendSelectedMessage} suggestedPrompt={agentPrompt} selectionLabel={selectionLabel} selectionExpressions={selectedFeature?.expressions} upstream={continuationSource ? [] : upstreamParameters(cloud.document, cloud.selectionContext)} selectionKey={JSON.stringify(continuationSource || cloud.selectionContext)} onClearSelection={()=>{cloud.clearSelection?.();setContinuation(null);}} blockedReason={agentBlockedReason} />}
        agentCollapsed={agentCollapsed && !conversationOnly}
        header={<><WorkspaceHeader onMechanical={() => guardDraft(openModel)} compact={conversationOnly} canPreview={(!conversationOnly && hasPreview) || Boolean(documentView.error) || view !== "mechanical"} activeTool={drawer} documentSynced={cloud.connected} documentSyncStatus={cloud.syncStatus} documentSyncError={cloud.error} viewMode={documentView.identity?.mode} canExport={canExport} connection={connectionState} onBack={() => navigate("overview")} onProperties={openParameters} onVersions={() => openDrawer("versions")} onTools={() => openDrawer("tools")} onChecks={() => setChecksOpen(true)} onExport={() => setExportOpen(true)} onMenu={openSidebar} onPreview={() => modelOpen || view !== "mechanical" ? askAgent() : openModel()} onSettings={() => setSettingsOpen(true)} previewOpen={modelOpen || view !== "mechanical"} project={model.project} />
          {!conversationOnly && (modelOpen || agentCollapsed) && !drawer && ["failed","cancelled","needs_input","candidate"].includes(task.phase) ? <button type="button" className="ww-mobile-task-alert workspace-button"
            onClick={() => task.phase === "candidate" ? openReview(task.changeSetId) : askAgent()}>{task.phase === "candidate" ? task.waitingForSave ? "继续保存" : "审阅候选与参数变化" : `${task.title} · 点击处理`}</button> : null}</>}
        inspector={drawerContent}
        inspectorCollapsed={inspectorCollapsed}
        inspectorOverlayOpen={drawer !== null}
        onInspectorOverlayClose={closeDrawer}
        mobilePreviewOpen={modelOpen || view !== "mechanical"}
        onAgentCollapse={() => setAgentCollapsed(false)}
        onInspectorCollapse={closeDrawer}
        sidebar={<ProjectSidebar collapsed={sidebarCollapsed} mobileOpen={mobileSidebar} onCollapse={() => setSidebarCollapsed((value) => !value)} onLogout={() => guardDraft(onLogout)} onMobileClose={() => setMobileSidebar(false)} onNavigate={navigate} onNewProject={createProject} onSettings={() => setSettingsOpen(true)} onUserUpdate={onUserUpdate} user={user} />}
      >
        {view === "overview" ? <ProjectFlow onOpenStage={openStage} project={model.project} stages={model.stages} task={model.task} /> : null}
        {view === "simulation" ? <section className="ww-design-page ww-analysis" aria-label="结构仿真工作台">
          <div className="ww-design-content">
          <button type="button" className="ww-breadcrumb" onClick={()=>navigate("overview")}><Icon name="layers" size={16}/>项目流程</button>
          <h1 className="type-display-heading">结构仿真</h1>
          {documentView.document?.fcstd ? <EngineeringTasks key={`simulation:${viewKey}`} document={documentView.document} initiallyOpen onTasksChange={onEngineeringTasksChange} />
            : <p role="status">提交原生 CAD 模型后可配置材料、载荷与边界条件。</p>}
          </div>
        </section> : null}
        {view === "mechanical" && (!conversationOnly || !hasPreview) ? <div ref={attachModel} className="ww-model-slot" /> : null}
      </WorkspaceShell>
      <dialog ref={focusDialog} className="ww-focus-preview" aria-label="模型预览"
        onClick={event => { if (event.target === event.currentTarget) setFocusPanel(null); }}
        onCancel={event => { event.preventDefault(); setFocusPanel(null); }}/>
      {view === "mechanical" ? createPortal(mechanical, modelHost, panel.id) : null}

      {pendingRequest && (!panel.isGenerating || connectionState !== "connected") ? <div role="status" className="fixed bottom-16 left-1/2 z-40 flex w-[min(90%,480px)] -translate-x-1/2 flex-wrap items-center gap-2 rounded border border-amber-300 bg-amber-50 p-3 type-caption">
        原请求尚待确认 · {pendingRequest.idempotency_key.slice(0,8)}
        <button className="workspace-button" type="button" disabled={connectionState !== "connected"} onClick={retryPendingSubmission}>查询原请求状态</button>
      </div> : null}

      {(!reviewChangeId || cloud.document) && <ChangeSetDialog
        canCommit={!reviewChangeId || (cloud.connected && cloud.document?.can_commit === true && !retryPending)}
        key={`${panel.id}:${reviewChangeId || "legacy"}:${changesOpen}`}
        activeSnapshotId={model.result?.snapshot_id}
        changeSetId={reviewChangeId}
        initialReviewNote={selectedReview?.note}
        documentId={cloud.document?.document_id}
        onAskAgent={(prompt, source) => { setContinuation(source ? { ...source, panelId: panel.id } : null); closeReview(); documentView.showCommitted(); askAgent(prompt); }}
        onClose={closeReview}
        onDurableChangeSet={syncDurableChangeSet}
        onReviewed={async (status) => {
          await cloud.refresh?.();
          // A rejected/requested-change candidate restores its input draft. A
          // background refresh must not act like the user leaving that draft.
          if (status === "committed" || status === "rolled_back") documentView.showCommitted();
        }}
        onRestore={restoreSnapshot}
        open={changesOpen}
        panelId={panel.id}
      />}

      <SettingsDrawer onClose={() => setSettingsOpen(false)} open={settingsOpen} />
    </div>
  );
}
