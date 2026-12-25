import { useCallback, useEffect, useRef, useState } from "react";
import { getAuthToken, onSessionRefreshed } from "../auth";
import { webSocketAuthProtocol } from "../adapters/durableTaskAdapter";
import { applyDocumentEvent } from "../adapters/documentAdapter";
import { observeDocument, forgetDocument } from "../stores/documentHeads";
import { getCloudDocument, updateDocumentPresence } from "../services/clients/documents";
import { EngineeringApiError } from "../services/clients/http";
import { guardDraft } from "../stores/draftGuard";
import type { CloudDocument, DocumentCollaboration, DocumentEvent, SelectionContext } from "../types/document";
import type { DocumentSyncStatus } from '../adapters/workspaceStatus';

export interface CloudDocumentConnection {
  document: CloudDocument | null; collaboration: DocumentCollaboration | null;
  selectedId: string | null; select: (id: string | null) => void;
  connected: boolean; error: string | null;
  syncStatus?: DocumentSyncStatus;
  selectionContext?: SelectionContext | null;
  selectionStale?: boolean;
  inspectedFeatureId?: string | null;
  clearSelection?: () => void;
  selectTopology?: (id: string, selector: NonNullable<SelectionContext["topology_selector"]>) => void;
  refresh?: () => Promise<CloudDocument | null>;
}

function accessLost(reason: unknown) {
  return reason instanceof EngineeringApiError && [401, 403, 404].includes(reason.httpStatus ?? 0);
}

export function useCloudDocument(documentId: string | null): CloudDocumentConnection {
  const [snapshot, setSnapshot] = useState<CloudDocument | null>(null);
  const [collaboration, setCollaboration] = useState<DocumentCollaboration | null>(null);
  const [selectedContext, setSelectedContext] = useState<(SelectionContext & { documentId: string }) | null>(null);
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sync, setSync] = useState<{ documentId: string | null; status: DocumentSyncStatus }>({ documentId, status: 'syncing' });
  const current = useRef<CloudDocument | null>(null);
  const selection = useRef<string | null>(null);
  const revoke = useRef<(() => void) | null>(null);
  const refresh = useCallback(async () => {
    if (!documentId) return null;
    const access = revoke.current;
    let doc: CloudDocument;
    try {
      doc = await getCloudDocument(documentId);
      if (doc?.document_id !== documentId || !Number.isSafeInteger(doc.event_sequence)) throw new Error("文档身份不匹配");
    }
    catch (reason) {
      if (access !== revoke.current) return null;
      if (accessLost(reason)) access?.();
      else if (current.current?.document_id === documentId) { setError(reason instanceof Error ? reason.message : '文档同步失败'); setSync({ documentId, status: 'failed' }); }
      throw reason;
    }
    if (access !== revoke.current || current.current?.document_id !== documentId) return null;
    if (doc.event_sequence >= current.current.event_sequence) {
      current.current = doc; observeDocument(doc); setSnapshot(doc); setError(null); setSync({ documentId, status: connected ? 'synced' : 'disconnected' });
    }
    return current.current;
  }, [documentId, connected]);
  const document = snapshot?.document_id === documentId ? snapshot : null;
  // An existing property editor needs the new head to reconcile its
  // submitted operation. Keeping that editor mounted grants no selection
  // authority to the agent, and never carries an edge or face across heads.
  const inspected = document && selectedContext?.documentId === document.document_id
    ? document.features.find(f => f.id === selectedContext.feature_ids[0]) : undefined;
  const selectedId = inspected && document && selectedContext &&
    selectedContext.revision_id === document.head_revision_id && selectedContext.state_version === document.state_version
    ? inspected.id : null;
  useEffect(() => { selection.current = selectedId; }, [selectedId]);

  useEffect(() => {
    if (!documentId) return;
    let closed = false;
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout>;
    let firstSnapshot: ReturnType<typeof setTimeout>;
    const clientId = crypto.randomUUID();
    const denyAccess = () => {
      if (closed) return;
      closed = true;
      clearTimeout(timer);
      clearTimeout(firstSnapshot);
      socket?.close();
      current.current = null;
      setSnapshot(null); setCollaboration(null); setSelectedContext(null);
      forgetDocument(documentId);
      setConnected(false); setError("文档访问权限已失效"); setSync({ documentId, status: "failed" });
    };
    revoke.current = denyAccess;
    const heartbeat = () => {
      if (!closed && socket?.readyState === WebSocket.OPEN) {
        const source = socket;
        void updateDocumentPresence(documentId, clientId, selection.current).catch((e: unknown) => {
          if (closed || socket !== source || source.readyState !== WebSocket.OPEN) return;
          if (accessLost(e)) denyAccess();
          else setError(e instanceof Error ? e.message : "在线状态同步失败");
        });
      }
    };
    const open = () => {
      if (closed) return;
      if (!navigator.onLine) {
        setError("网络已断开，等待重新连接");
        setConnected(false); setSync({ documentId, status: 'disconnected' }); return;
      }
      const base = new URL(import.meta.env.VITE_API_BASE || window.location.origin);
      base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
      base.pathname = `/api/documents/${encodeURIComponent(documentId)}/stream`;
      const workspace = new URLSearchParams(window.location.search).get("workspace");
      if (workspace) base.searchParams.set("workspace", workspace);
      const auth = webSocketAuthProtocol(getAuthToken() || import.meta.env.VITE_API_TOKEN);
      const stream = new WebSocket(base.toString(), auth ? [auth] : undefined);
      socket = stream;
      clearTimeout(firstSnapshot);
      firstSnapshot = setTimeout(() => {
        if (closed || socket !== stream) return;
        setConnected(false);
        setError("文档读取超时，正在重连");
        setSync({ documentId, status: 'disconnected' });
        stream.close();
      }, 20000);
      stream.onmessage = (message) => {
        if (closed || socket !== stream) return;
        try {
          const event = JSON.parse(message.data) as { type: string; data: unknown };
          if (event.type === "document_snapshot") {
            const doc = event.data as CloudDocument;
            clearTimeout(firstSnapshot);
            if (doc?.document_id !== documentId || !Number.isSafeInteger(doc.event_sequence)) throw new Error("文档身份不匹配");
            if (current.current?.document_id === documentId && current.current.event_sequence > doc.event_sequence) {
              throw new Error("文档版本滞后，正在重连");
            }
            current.current = doc;
            observeDocument(doc);
            setSnapshot(doc); setError(null); setConnected(true); setSync({ documentId, status: 'synced' });
            heartbeat();
          } else if (event.type === "document_event" && current.current?.document_id === documentId) {
            const doc = applyDocumentEvent(current.current, event.data as DocumentEvent);
            current.current = doc; setSnapshot(doc);
            observeDocument(doc);
          } else if (event.type === "document_collaboration") {
            setCollaboration(event.data as DocumentCollaboration);
          }
        } catch (e) {
          setError(e instanceof Error ? e.message : "文档同步失败");
          setSync({ documentId, status: 'failed' });
          stream.close();
        }
      };
      stream.onerror = () => { if (!closed && socket === stream) { setError("文档连接失败，正在重连"); setSync({ documentId, status: 'disconnected' }); } };
      stream.onclose = async (event) => {
        if (closed || socket !== stream) return;
        clearTimeout(firstSnapshot);
        setConnected(false);
        setSync(previous => ({ documentId, status: previous.documentId === documentId && previous.status === 'failed' ? 'failed' : 'disconnected' }));
        if (event.code === 4003) return denyAccess();
        // A rejected WebSocket handshake can hide a permission error behind 1006.
        if (event.code === 1006 && navigator.onLine) {
          try {
            await getCloudDocument(documentId, AbortSignal.timeout(8000));
          } catch (reason) {
            if (socket === stream && accessLost(reason)) return denyAccess();
          }
          if (closed || socket !== stream) return;
        }
        if (navigator.onLine) timer = setTimeout(open, 2000);
      };
    };
    const offline = () => {
      if (closed) return;
      clearTimeout(timer); clearTimeout(firstSnapshot); socket?.close();
      setError("网络已断开，等待重新连接");
      setConnected(false); setSync({ documentId, status: 'disconnected' });
    };
    const online = () => {
      clearTimeout(timer);
      if (socket?.readyState !== WebSocket.OPEN && socket?.readyState !== WebSocket.CONNECTING) open();
    };
    const stopRefreshListener = onSessionRefreshed(() => {
      if (closed) return;
      clearTimeout(timer);
      const previous = socket;
      socket = null;
      previous?.close();
      setConnected(false); setError(null); setSync({ documentId, status: 'syncing' });
      open();
    });
    window.addEventListener('offline', offline); window.addEventListener('online', online);
    open();
    const interval = setInterval(heartbeat, 15000);
    return () => {
      closed = true; revoke.current = null; stopRefreshListener(); clearTimeout(timer); clearTimeout(firstSnapshot); clearInterval(interval); socket?.close(); forgetDocument(documentId);
      window.removeEventListener('offline', offline); window.removeEventListener('online', online);
    };
  }, [documentId]);

  const select = (id: string | null) => {
    if (id && id === selectedId && !selectedContext?.topology_selector) return;
    guardDraft(() => {
      setSelectedContext(document && id ? { documentId: document.document_id, revision_id: document.head_revision_id,
        state_version: document.state_version, feature_ids: [id] } : null);
    });
  };
  const selectTopology = (id: string, selector: NonNullable<SelectionContext["topology_selector"]>) => {
    const feature = document?.features.find(item => item.id === id);
    const bindings = selector.schema_version === "topology-selector.v2" ? feature?.native_topology_bindings : feature?.topology_bindings;
    if (!document?.editable_subelements?.includes(selector.subelement_kind) || selector.revision_id !== document.head_revision_id || !bindings?.some(binding => JSON.stringify(binding) === JSON.stringify(selector))) return;
    guardDraft(() => { setSelectedContext({ documentId: document.document_id, revision_id: document.head_revision_id, state_version: document.state_version, feature_ids: [id], topology_selector: selector }); });
  };
  const selectionContext = selectedId && selectedContext
    ? { revision_id: selectedContext.revision_id, state_version: selectedContext.state_version, feature_ids: selectedContext.feature_ids, ...(selectedContext.topology_selector ? { topology_selector: selectedContext.topology_selector } : {}) } : null;
  return { document, collaboration: document ? collaboration : null,
    inspectedFeatureId: !selectedContext?.topology_selector ? inspected?.id : null,
    selectedId, selectionStale: !!selectedContext && selectedContext.documentId === documentId && !selectedId,
    select, selectTopology, selectionContext, clearSelection: () => setSelectedContext(null), refresh, connected: Boolean(document && connected),
    syncStatus: sync.documentId === documentId ? sync.status : 'syncing', error };
}
