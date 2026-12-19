import { cancelDurableTask, getDurableTaskSnapshot } from "../services/clients/tasks";
import { EngineeringApiError } from "../services/clients/http";
import { dispatchSessionMessage } from "../controllers/sessionMessages";
import type { RequirementBasis } from "../types/requirements";
import { useCallback, useEffect, useRef, useState } from "react";
import { getAuthToken, onSessionRefreshed } from "../auth";
import { observedDocument } from "../stores/documentHeads";
import {
  durableEventStep,
  durableResultNeedsCommit,
  durableWriteIdentity,
  shouldApplyDurableEvent,
  webSocketAuthProtocol,
} from "../adapters/durableTaskAdapter";
import { createId } from "../lib/createId";
import {
  emptyDurableContext,
  useSessionStore,
} from "../stores/sessionStore";
import type {
  AssemblyPartInfo,
  CapabilitySelection,
  DurableWSMessage,
  GenerationResult,
  ManufacturingProfile,
  WSMessage,
  ConnectionState,
} from "../types";
import type { PanelState } from "../stores/sessionStore";
import type { SelectionContext } from "../types/document";
import { pendingSubmission, rememberSubmission } from "../stores/pendingSubmissions";

const MAX_RECONNECT_ATTEMPTS = 5;
const SILENT_TASK_MS = 25000;
const isTerminal = (status?: string | null) => ["succeeded","failed","cancelled","timed_out"].includes(status || "");
const BASE_RECONNECT_DELAY_MS = 1000;
const PENDING_CHANGE_SET_MESSAGE = "当前有待审阅候选，请先应用或拒绝此候选，再基于已保存版本修改。";

export type { ConnectionState } from '../types';

export function durableIdentityPayload(panel: PanelState) {
  const durable = panel.durable || emptyDurableContext();
  const doc = durable.branchId ? observedDocument(durable.branchId) : undefined;
  // New requests use the document stream's observed Head and generation.
  // Submitted requests retain their frozen identity in pendingSubmissions.
  return durableWriteIdentity(durable, doc);
}

export function operationIntentForPanel(
  panel: PanelState | undefined,
): "generate" | "modify" {
  const document = panel?.durable?.branchId ? observedDocument(panel.durable.branchId) : null;
  if (document) return document.modeling_backend ? "modify" : "generate";
  if (panel?.durable?.branchId) return panel.result?.success && panel.result.revision_id === panel.durable.currentRevisionId ? "modify" : "generate";
  return panel?.result?.success ? "modify" : "generate";
}

function hasPendingChangeSet(panel: PanelState | undefined): boolean {
  if (panel?.durable?.changeSetId && panel.durable.changeSetStatus === "pending_review") return true;
  return durableResultNeedsCommit(
    panel?.result,
    panel?.durable?.currentRevisionId,
    panel?.result?.change_set_id === panel?.durable?.changeSetId
      ? panel?.durable?.changeSetStatus : null,
    panel?.durable?.workflowRunId,
  );
}

function requestPanelReplay(ws: WebSocket) {
  const state = useSessionStore.getState();
  const panelIds = new Set<string>();
  if (state.activePanelId) {
    panelIds.add(state.activePanelId);
  }
  for (const panel of state.panels) {
    panelIds.add(panel.id);
  }

  for (const panelId of panelIds) {
    const panel = state.panels.find((item) => item.id === panelId);
    ws.send(JSON.stringify({
      type: "restore_context",
      panel_id: panelId,
      code: panel?.result?.code || "",
      assembly_parts: panel?.result?.assembly_parts || [],
    }));
  }
}

export function useWebSocket() {
  const wsRef = useRef<WebSocket | null>(null);
  const durableWsRef = useRef<WebSocket | null>(null);
  const reconnectAttemptRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const {
    sessionId,
    setRunCreated,
    setDurableWorkflowStarted,
    setStep,
    setAgentStep,
    addArtifactUpdate,
    setResult,
    setError,
    applyDurableSnapshot,
    applyDurableEvent,
    setDurableTaskStatus,
    resetDurableEventCursor,
  } = useSessionStore();
  const activePanelId = useSessionStore((state) => state.activePanelId);
  const durableWorkflowRunId = useSessionStore((state) => (
    state.panels.find((panel) => panel.id === state.activePanelId)
      ?.durable?.workflowRunId || null
  ));
  const [refresh, setRefresh] = useState(0);
  const [issue, setIssue] = useState<{id:string; message:string} | null>(null);
  const cancelLock = useRef<string | null>(null);
  const [cancel, setCancel] = useState<{id:string; error?:string} | null>(null);
  const taskStatus = useSessionStore(state => state.panels.find(p => p.id === activePanelId)?.durable?.taskStatus);
  const cancellable = !!durableWorkflowRunId && ["running","pending","planning","waiting_confirmation"].includes(taskStatus || "");
  const reconnect = useCallback(() => {
    reconnectAttemptRef.current = 0;
    setRefresh(n => n + 1);
  }, []);
  const [connectionState, setConnectionState] = useState<ConnectionState>("connecting");

  useEffect(() => {
    let disposed = false;
    let startupTimer: ReturnType<typeof setTimeout> | null = null;

    const openSocket = () => {
      if (disposed) return;
      setConnectionState(reconnectAttemptRef.current > 0 ? "reconnecting" : "connecting");

      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const apiBase = import.meta.env.VITE_API_BASE || window.location.host;
      const host = apiBase.replace(/^https?:\/\//, "");
      const token = getAuthToken() || import.meta.env.VITE_API_TOKEN;
      const authProtocol = webSocketAuthProtocol(token);
      const ws = new WebSocket(`${protocol}//${host}/ws/${sessionId}`, authProtocol ? [authProtocol] : undefined);
      wsRef.current = ws;

      ws.onopen = () => {
        if (disposed || wsRef.current !== ws) return;
        setConnectionState("connected");
        const state = useSessionStore.getState();
        requestPanelReplay(ws);
        for (const panel of state.panels) {
          const pending = pendingSubmission(state.ownerId, sessionId, panel.id);
          if (pending) ws.send(JSON.stringify({type:"recover_submission",panel_id:panel.id,idempotency_key:pending.idempotency_key}));
          if (panel.isGenerating && !pending) {
            ws.send(JSON.stringify({
              type: "restore_task",
              panel_id: panel.id,
              workflow_run_id: panel.durable?.workflowRunId,
            }));
          }
        }
        reconnectAttemptRef.current = 0;
      };

      ws.onmessage = (event) => {
        if (disposed || wsRef.current !== ws) return;
        try {
          const msg: WSMessage = JSON.parse(event.data);
          dispatchSessionMessage(msg, sessionId, useSessionStore.getState(), data => ws.send(data));
        } catch {
          console.error("Failed to parse WebSocket message");
        }
      };

      ws.onerror = () => {};

      ws.onclose = (event) => {
        if (disposed || wsRef.current !== ws) return;
        wsRef.current = null;
        const state = useSessionStore.getState();
        for (const panel of state.panels) {
          if (panel.submissionPending && pendingSubmission(state.ownerId,sessionId,panel.id)) {
            setError("连接中断，任务是否受理尚未确认。请查询原请求状态。",panel.id);
          }
        }

        if (event.code === 1000) {
          setConnectionState("disconnected");
          return;
        }

        if (reconnectAttemptRef.current < MAX_RECONNECT_ATTEMPTS) {
          const attempt = reconnectAttemptRef.current;
          const delay = BASE_RECONNECT_DELAY_MS * 2 ** attempt + Math.random() * BASE_RECONNECT_DELAY_MS;
          reconnectAttemptRef.current = attempt + 1;
          setConnectionState("reconnecting");
          reconnectTimerRef.current = setTimeout(openSocket, delay);
        } else {
          setConnectionState("disconnected");
        }
      };
    };

    reconnectAttemptRef.current = 0;
    // React StrictMode mounts, cleans up, then mounts effects again in development.
    // Defer the initial socket by one task so the throwaway effect is cancelled
    // before it creates a CONNECTING socket that Chrome reports as a warning.
    startupTimer = setTimeout(openSocket, 0);
    const stopRefreshListener = onSessionRefreshed(() => {
      if (disposed) return;
      if (startupTimer) clearTimeout(startupTimer);
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
      const previous = wsRef.current;
      wsRef.current = null;
      previous?.close(1000);
      reconnectAttemptRef.current = 0;
      openSocket();
    });

    return () => {
      disposed = true;
      stopRefreshListener();
      if (startupTimer) {
        clearTimeout(startupTimer);
        startupTimer = null;
      }
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      const ws = wsRef.current;
      wsRef.current = null;
      ws?.close(1000);
    };
  }, [refresh, sessionId, setRunCreated, setDurableWorkflowStarted, setStep, setAgentStep, addArtifactUpdate, setResult, setError]);

  useEffect(() => {
    if (!durableWorkflowRunId) return;
    const report = (message:string) => setIssue({id:durableWorkflowRunId,message});
    const currentPanel = () => {
      const state = useSessionStore.getState();
      const panel = state.panels.find(p => p.id === activePanelId);
      return state.activePanelId === activePanelId && !panel?.submissionPending &&
        panel?.durable?.workflowRunId === durableWorkflowRunId ? panel : null;
    };
    let disposed = false;
    const validSnapshot = (snapshot: Awaited<ReturnType<typeof getDurableTaskSnapshot>>) => {
      const active = currentPanel()?.durable;
      return !!active && snapshot?.id === durableWorkflowRunId && Number.isSafeInteger(snapshot.last_event_sequence) &&
        snapshot.last_event_sequence >= 0 && typeof snapshot.kind === "string" && !!snapshot.request_payload && !!snapshot.status &&
        (!active.projectId || snapshot.project_id === active.projectId) &&
        (!active.branchId || snapshot.request_payload.branch_id === active.branchId);
    };
    let reconnectAttempts = 0;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const openDurableSocket = () => {
      if (disposed) return;
      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const apiBase = import.meta.env.VITE_API_BASE || window.location.host;
      const host = apiBase.replace(/^https?:\/\//, "");
      const token = getAuthToken() || import.meta.env.VITE_API_TOKEN;
      const panel = useSessionStore.getState().panels.find(
        (candidate) => candidate.id === activePanelId,
      );
      const cursor = panel?.durable?.lastEventSequence || 0;
      const query = new URLSearchParams({ after_sequence: String(cursor) });
      const workspace = new URLSearchParams(window.location.search).get("workspace");
      if (workspace) query.set("workspace", workspace);
      const authProtocol = webSocketAuthProtocol(token);
      const socket = new WebSocket(
        `${protocol}//${host}/ws/tasks/${durableWorkflowRunId}?${query}`,
        authProtocol ? [authProtocol] : undefined,
      );
      durableWsRef.current = socket;

      // The watermark describes replay only. It must never advance the event cursor.
      let replayThrough: number | undefined;
      let complete = false;
      let silenceTimer: ReturnType<typeof setTimeout> | undefined;
      let check: AbortController | undefined;

      // The server sends changes only. A silent stream is a reason to read the
      // same task, never evidence of a timeout or permission to resubmit.
      const monitorSilence = () => {
        clearTimeout(silenceTimer);
        check?.abort();
        if (complete || replayThrough === undefined || isTerminal(currentPanel()?.durable?.taskStatus)) return;
        silenceTimer = setTimeout(async () => {
          if (disposed || durableWsRef.current !== socket || !currentPanel()) return;
          const probe = new AbortController();
          check = probe;
          try {
            const snapshot = await getDurableTaskSnapshot(durableWorkflowRunId,
              AbortSignal.any([probe.signal, AbortSignal.timeout(12000)]));
            const active = currentPanel()?.durable;
            if (disposed || probe.signal.aborted || durableWsRef.current !== socket || !active) return;
            if (!validSnapshot(snapshot) || snapshot.last_event_sequence < active.lastEventSequence ||
                snapshot.last_event_sequence < (active.snapshot?.last_event_sequence ?? 0)) {
              report("任务状态尚未同步，请重新连接");
              socket.close(4000);
              return;
            }
            applyDurableSnapshot(snapshot,activePanelId);
            const applied = currentPanel()?.durable;
            if (applied?.snapshot?.status !== snapshot.status || applied.snapshot.last_event_sequence !== snapshot.last_event_sequence) {
              socket.close(4000);
              return;
            }
            setIssue(null);
            const terminal = isTerminal(snapshot.status);
            if (terminal) setCancel(null);
            if (snapshot.last_event_sequence > applied.lastEventSequence) {
              // Keep the real event cursor. Reconnect to fill the gap without animating replay.
              socket.close(4000);
            } else if (terminal) {
              complete = true;
              socket.close(1000);
            } else monitorSilence();
          } catch (error) {
            if (disposed || probe.signal.aborted || durableWsRef.current !== socket || !currentPanel()) return;
            socket.close(error instanceof EngineeringApiError && [401,403,404].includes(error.httpStatus ?? 0) ? 4003 : 4000);
          }
        }, SILENT_TASK_MS);
      };
      const firstSnapshotTimer = window.setTimeout(() => {
        if (!disposed && durableWsRef.current === socket && replayThrough === undefined) {
          report("等待任务快照超时，正在重新连接");
          socket.close(4000);
        }
      },15000);
      socket.onmessage = (raw) => {
        if (disposed || durableWsRef.current !== socket || !currentPanel()) return;
        try {
          const message: DurableWSMessage = JSON.parse(raw.data);
          if (message.type === "task_snapshot") {
            if (message.data.id !== durableWorkflowRunId) return;
            if (!validSnapshot(message.data)) {
              socket.close(4000);
              return;
            }
            clearTimeout(firstSnapshotTimer);
            const first = replayThrough === undefined;
            replayThrough ??= message.data.last_event_sequence;
            if (message.data.last_event_sequence < (currentPanel()?.durable?.snapshot?.last_event_sequence ?? 0)) {
              report("任务状态尚未同步，请重新连接");
            } else {
              reconnectAttempts = 0;
              setIssue(null);
              if (first || ["succeeded","failed","timed_out","cancelled"].includes(message.data.status)) {
                setCancel(value=>value?.id===durableWorkflowRunId && (value.error || !first) ? null : value);
              }
            }
            applyDurableSnapshot(message.data, activePanelId,first);
            monitorSilence();
            return;
          }
          if (message.type === "task_event") {
            if (message.data.workflow_run_id !== durableWorkflowRunId) return;
            const current = useSessionStore.getState().panels.find(
              (candidate) => candidate.id === activePanelId,
            )?.durable?.lastEventSequence || 0;
            if (!shouldApplyDurableEvent(current, message.data)) return;
            monitorSilence();
            applyDurableEvent(message.data, activePanelId);
            setStep(durableEventStep(message.data, replayThrough ?? Infinity), activePanelId);
            return;
          }
          if (message.type === "task_stream_complete") {
            if (message.data.workflow_run_id !== durableWorkflowRunId) return;
            const latest = currentPanel()?.durable?.snapshot;
            complete = !!latest && latest.status === message.data.status &&
              latest.last_event_sequence === message.data.last_event_sequence &&
              ["succeeded","failed","cancelled","timed_out"].includes(latest.status);
            if (!complete) return;
            setDurableTaskStatus(
              message.data.status,
              message.data.last_event_sequence,
              activePanelId,
            );
            setStep(null, activePanelId);
            return;
          }
          if (message.type === "cursor_expired") {
            resetDurableEventCursor(
              message.data.earliest_sequence - 1,
              activePanelId,
            );
          }
        } catch {
          report("任务数据异常，正在重新同步");
          socket.close(4000);
        }
      };
      socket.onclose = async (event) => {
        clearTimeout(firstSnapshotTimer);
        clearTimeout(silenceTimer);
        check?.abort();
        if (disposed || durableWsRef.current !== socket) return;
        durableWsRef.current = null;
        if (complete) return;
        report("连接中断，正在同步任务状态");
        if (event.code === 4003) {
          report("无法访问任务，请检查登录和工作区权限");
          return;
        }
        // Browsers hide a rejected handshake behind code 1006. The snapshot
        // endpoint distinguishes permission loss from a network interruption.
        if (event.code === 1006) {
          try {
            const snapshot = await getDurableTaskSnapshot(durableWorkflowRunId, AbortSignal.timeout(12000));
            if (!disposed && !durableWsRef.current && validSnapshot(snapshot) &&
                snapshot.last_event_sequence >= (currentPanel()?.durable?.lastEventSequence ?? 0)) {
              applyDurableSnapshot(snapshot,activePanelId);
              const applied = currentPanel()?.durable;
              if (isTerminal(snapshot.status) && applied?.taskStatus === snapshot.status &&
                  applied.snapshot?.last_event_sequence === snapshot.last_event_sequence) {
                setCancel(null);
                if (applied.lastEventSequence >= snapshot.last_event_sequence) {
                  setIssue(null);
                  return;
                }
              }
            }
          }
          catch (error) {
            if (disposed || durableWsRef.current) return;
            if (error instanceof EngineeringApiError && [401, 403, 404].includes(error.httpStatus ?? 0)) {
              report("无法访问任务，请检查登录和工作区权限");
              return;
            }
          }
          if (disposed || durableWsRef.current) return;
        }
        if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
          report("任务状态同步中断，请重新连接");
          return;
        }
        const delay = BASE_RECONNECT_DELAY_MS * 2 ** reconnectAttempts;
        reconnectAttempts += 1;
        reconnectTimer = setTimeout(openDurableSocket, delay);
      };
    };

    openDurableSocket();
    const stopRefreshListener = onSessionRefreshed(() => {
      if (disposed) return;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      const previous = durableWsRef.current;
      durableWsRef.current = null;
      previous?.close(1000);
      reconnectAttempts = 0;
      openDurableSocket();
    });
    return () => {
      disposed = true;
      stopRefreshListener();
      if (reconnectTimer) clearTimeout(reconnectTimer);
      const socket = durableWsRef.current;
      durableWsRef.current = null;
      socket?.close(1000);
    };
  }, [
    activePanelId,
    applyDurableEvent,
    applyDurableSnapshot,
    durableWorkflowRunId,
    resetDurableEventCursor,
    setDurableTaskStatus,
    refresh,
    setStep,
  ]);

  const sendSubmission = useCallback((request: Record<string, unknown> & {panel_id:string;idempotency_key:string}) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    const {ownerId,sessionId:sourceSession} = useSessionStore.getState();
    if (!rememberSubmission(ownerId,sourceSession,request.panel_id,request)) {
      setError("原请求尚待确认，或浏览器无法保存恢复信息。请先查询原请求状态。",request.panel_id);
      return false;
    }
    try { ws.send(JSON.stringify(request)); }
    catch { setError("发送结果尚未确认，原始请求已保留，请查询原请求状态。",request.panel_id); return false; }
    window.setTimeout(()=>{
      const current = useSessionStore.getState();
      if (ownerId !== current.ownerId || sourceSession !== current.sessionId) return;
      const pending = pendingSubmission(current.ownerId,current.sessionId,request.panel_id);
      if (pending?.idempotency_key === request.idempotency_key && current.panels.some(p=>p.id===request.panel_id && p.submissionPending)) {
        setError("等待受理超时，原始请求已保留。请查询原请求状态。",request.panel_id);
      }
    },20000);
    return true;
  },[setError]);

  const retryPendingSubmission = useCallback(() => {
    const state = useSessionStore.getState();
    const pending = pendingSubmission(state.ownerId,state.sessionId,state.activePanelId);
    const ws = wsRef.current;
    if (!pending || ws?.readyState !== WebSocket.OPEN) return false;
    try { ws.send(JSON.stringify({type:"recover_submission",panel_id:state.activePanelId,idempotency_key:pending.idempotency_key})); }
    catch { reconnect(); return false; }
    return true;
  },[reconnect]);

  const sendMessage = useCallback((
    text: string,
    capability: CapabilitySelection = "auto",
    manufacturingProfile: ManufacturingProfile | null = null,
    selectionContext?: SelectionContext | null,
    requirementBasis?: RequirementBasis,
    sourceCandidateRevisionId?: string,
  ) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    const state = useSessionStore.getState();
    const panelId = state.activePanelId;
    const panel = state.panels.find((candidate) => candidate.id === panelId);
    if (operationIntentForPanel(panel) === "modify" && hasPendingChangeSet(panel)) {
      setError(PENDING_CHANGE_SET_MESSAGE, panelId);
      return false;
    }
    const identity = panel ? durableIdentityPayload(panel) : {};
    const message = {
      type: "user_message",
      text,
      operation_intent: sourceCandidateRevisionId ? "modify" : operationIntentForPanel(panel),
      capability,
      panel_id: panelId,
      workflow_run_id: panel?.durable?.workflowRunId || undefined,
      manufacturing_profile: manufacturingProfile,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
      ...(selectionContext ? { selection_context: selectionContext } : {}),
      ...(requirementBasis ? { requirement_basis: requirementBasis } : {}),
      ...(sourceCandidateRevisionId ? { source_candidate_revision_id: sourceCandidateRevisionId } : {}),
    };
    return sendSubmission(message);
  }, [sendSubmission, setError]);

  const executeCode = useCallback((code: string) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    const state = useSessionStore.getState();
    const panelId = state.activePanelId;
    const panel = state.panels.find((candidate) => candidate.id === panelId);
    if (hasPendingChangeSet(panel)) {
      setError(PENDING_CHANGE_SET_MESSAGE, panelId);
      return false;
    }
    const identity = panel ? durableIdentityPayload(panel) : {};
    return sendSubmission({
      type: "execute_code",
      code,
      panel_id: panelId,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
    });
  }, [sendSubmission, setError]);

  const restoreRevision = useCallback((revisionId: string) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    const state = useSessionStore.getState();
    const panel = state.panels.find((candidate) => candidate.id === state.activePanelId);
    if (!panel || panel.isGenerating || !revisionId) return false;
    const identity = durableIdentityPayload(panel);
    if (!identity.project_id) return false;
    return sendSubmission({
      type: "restore_revision",
      source_revision_id: revisionId,
      panel_id: panel.id,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
    });
  }, [sendSubmission]);

  const resumeRun = useCallback((runId: string) => {
    const ws = wsRef.current;
    if (ws?.readyState !== WebSocket.OPEN) return false;
    const state = useSessionStore.getState();
    const panelId = state.activePanelId;
    const panel = state.panels.find(
      (candidate) => candidate.id === panelId,
    );
    const identity = panel ? durableIdentityPayload(panel) : {};
    return sendSubmission({
      type: "resume_run",
      run_id: runId,
      panel_id: panelId,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
    });
  }, [sendSubmission]);

  useEffect(() => {
    if (!cancellable || !cancel || cancel.id !== durableWorkflowRunId || cancel.error) {
      cancelLock.current = null;
      return;
    }
    const timer = setTimeout(() => setCancel({id:cancel.id,error:"取消结果尚未确认，请刷新状态后重试"}), 20000);
    return () => clearTimeout(timer);
  }, [cancellable, durableWorkflowRunId, cancel]);

  const cancelGeneration = useCallback(async () => {
    const active = useSessionStore.getState().getActivePanel();
    if (!cancellable || !durableWorkflowRunId || active.submissionPending ||
        active.durable?.workflowRunId !== durableWorkflowRunId ||
        !["running","pending","planning","waiting_confirmation"].includes(active.durable.taskStatus || "") ||
        cancelLock.current === durableWorkflowRunId || (cancel?.id === durableWorkflowRunId && !cancel.error)) return;
    cancelLock.current = durableWorkflowRunId;
    const request = {id:durableWorkflowRunId};
    setCancel(request);
    try {
      await cancelDurableTask(request.id);
    } catch {
      setCancel(current => current === request ? {...request,error:"未确认取消请求，请刷新任务状态后重试"} : current);
    }
  }, [cancel, cancellable, durableWorkflowRunId]);

  const modifyPart = useCallback((partName: string, instruction: string, partId?: string | null,
    viewedResult?: Pick<GenerationResult, "revision_id" | "code" | "assembly_parts"> | null) => {
    if (wsRef.current?.readyState !== WebSocket.OPEN) return false;
    const panelId = useSessionStore.getState().activePanelId;
    const panel = useSessionStore.getState().panels.find(
      (candidate) => candidate.id === panelId,
    );
    if (hasPendingChangeSet(panel)) {
      setError(PENDING_CHANGE_SET_MESSAGE, panelId);
      return false;
    }
    const identity = panel ? durableIdentityPayload(panel) : {};
    if (!viewedResult?.revision_id || viewedResult.revision_id !== identity.expected_base_revision_id) {
      setError("当前版本已更新，请等待模型同步后重新选择零件。", panelId);
      return false;
    }
    const sent = sendSubmission({
      type: "modify_part",
      part_name: partName,
      part_id: partId || undefined,
      instruction,
      panel_id: panelId,
      code: viewedResult.code || undefined,
      assembly_parts: viewedResult.assembly_parts || [],
      base_revision_id: viewedResult.revision_id,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
    });
    if (sent) useSessionStore.getState().addMessage({role:"user",content:`修改零件 ${partName}: ${instruction}`});
    return sent;
  }, [sendSubmission, setError]);

  const modifyParameters = useCallback((
    updates: { parameter_id: string; value: number }[],
    expectedStateSha256?: string | null,
  ) => {
    if (wsRef.current?.readyState !== WebSocket.OPEN) return false;
    const state = useSessionStore.getState();
    const panelId = state.activePanelId;
    const panel = state.panels.find((candidate) => candidate.id === panelId);
    if (hasPendingChangeSet(panel)) {
      setError(PENDING_CHANGE_SET_MESSAGE, panelId);
      return false;
    }
    const stateSha256 = expectedStateSha256
      || panel?.result?.parameter_state_sha256;
    if (!panel || !stateSha256 || updates.length === 0) return false;
    const identity = durableIdentityPayload(panel);
    if (!identity.project_id) return false;
    return sendSubmission({
      type: "modify_parameters",
      updates,
      expected_state_sha256: stateSha256,
      panel_id: panelId,
      ...identity,
      idempotency_key: identity.idempotency_key || createId(),
    });
  }, [sendSubmission, setError]);

  const restoreContext = useCallback((panelId: string, code = "", assemblyParts: AssemblyPartInfo[] = []) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "restore_context", panel_id: panelId, code, assembly_parts: assemblyParts }));
    }
  }, []);

  return {
    connectionState, reconnect,
    cancelPending: !!cancel && cancel.id === durableWorkflowRunId && !cancel.error && cancellable,
    streamNotice: (issue?.id === durableWorkflowRunId && issue?.message) ||
      (cancel?.id === durableWorkflowRunId && cancellable && cancel?.error) || "",
    pendingRequest: pendingSubmission(useSessionStore.getState().ownerId,sessionId,activePanelId),
    retryPendingSubmission,
    sendMessage,
    executeCode,
    restoreRevision,
    resumeRun,
    cancelGeneration,
    modifyPart,
    modifyParameters,
    restoreContext,
  };
}
