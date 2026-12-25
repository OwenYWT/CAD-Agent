import { useEffect, useState } from "react";
import type { DurableTaskSnapshot, GenerationResult } from "../types";
import type { CloudDocument, DocumentRevisionView, DocumentViewMode } from "../types/document";
import { getDocumentRevisionView } from "../services/clients/documents";
import { projectViewedDocument, viewIdentity } from "../adapters/documentView";
import { guardDraft } from "../stores/draftGuard";

export function useDocumentView(head: CloudDocument | null, connected: boolean, latest: GenerationResult | null, reviewStatus?: string | null, scope = "",
  task?: {taskId?: string | null; changeSetId?: string | null; status?: string | null; candidateRevisionId?: string | null; snapshot?: DurableTaskSnapshot | null}) {
  const [attempt,refresh] = useState(0);
  const [choice, setChoice] = useState<{ scope:string; documentId: string; mode: DocumentViewMode; revisionId: string; changeSetId?: string | null } | null>(null);
  const [loaded, setLoaded] = useState<{ key: string; evidence?: DocumentRevisionView; error?: string } | null>(null);
  const rejected = ["rejected", "changes_requested", "rolled_back"].includes(reviewStatus || "");
  const chosen = choice && choice.scope === scope && choice.documentId === head?.document_id && !(rejected && choice.mode === "candidate" && choice.revisionId === latest?.revision_id) ? choice : null;
  const candidate = task?.snapshot?.change_set;
  // The commit receipt and the new document head arrive independently.
  // Keep the same revision read-only until the head actually advances.
  const firstCandidate = ["pending_review", "accepted", "committed"].includes(reviewStatus || "") &&
    task?.status === "succeeded" && head && (candidate?.base_revision_id ?? latest?.expected_base_revision_id) === head.head_revision_id &&
    (candidate?.base_state_version == null || candidate.base_state_version === head.state_version) &&
    task.taskId && latest?.workflow_run_id === task.taskId && latest.change_set_id === task.changeSetId &&
    latest.revision_id === task.candidateRevisionId && !head?.fcstd && !head?.mesh && latest?.success && latest.change_set_id && latest.revision_id && latest.branch_id === head?.document_id
    ? { mode: "candidate" as const, revisionId: latest.revision_id, changeSetId: latest.change_set_id } : undefined;
  const requestedIdentity = head ? viewIdentity(head, chosen || firstCandidate) : null;
  const documentId = requestedIdentity?.documentId, revisionId = requestedIdentity?.viewedRevisionId;
  const key = [documentId,revisionId,head?.can_export,connected,attempt].join(":");
  useEffect(() => {
    if (!documentId || !revisionId) return;
    const controller = new AbortController();
    void getDocumentRevisionView(documentId, revisionId, AbortSignal.any([controller.signal, AbortSignal.timeout(20000)])).then(evidence => {
      const snapshot = evidence.snapshot;
      if (evidence.document_id !== documentId || evidence.revision_id !== revisionId ||
          (snapshot && ((snapshot.revision_id || snapshot.id) !== revisionId ||
            snapshot.result?.revision_id !== revisionId || snapshot.result.branch_id !== documentId ||
            (snapshot.branch_id && snapshot.branch_id !== documentId)))) throw new Error("返回的版本身份不匹配");
      if (!controller.signal.aborted) setLoaded({ key, evidence });
    }).catch((error: unknown) => {
      const message = error instanceof TypeError || error instanceof DOMException
        ? "读取版本失败，请检查连接后重试" : error instanceof Error ? error.message : "版本读取失败";
      if (!controller.signal.aborted) setLoaded({ key, error: message });
    });
    return () => controller.abort();
  }, [documentId, revisionId, key]);
  const evidence = loaded?.key === key ? loaded.evidence || null : null;
  const numberedIdentity = requestedIdentity && evidence ? { ...requestedIdentity, viewedRevisionNumber: evidence.revision_number } : requestedIdentity;
  const identity = numberedIdentity && evidence && numberedIdentity.mode !== "committed" && evidence.review_status
    ? {...numberedIdentity, mode: (["committed", "rolled_back", "rejected", "changes_requested"].includes(evidence.review_status) ? "history" : "candidate") as DocumentViewMode}
    : numberedIdentity;
  const document = head && identity ? projectViewedDocument(head, identity, evidence, connected) : null;
  const snapshot = evidence?.snapshot;
  const result = snapshot ? { ...snapshot.result, files: snapshot.files || {}, task_artifacts: undefined, snapshot_id: snapshot.id, revision_id: snapshot.revision_id || snapshot.id,
    project_id: snapshot.project_id, branch_id: documentId, version: snapshot.version } : null;
  const show = (mode: DocumentViewMode, revision: string, changeSetId?: string | null) => {
    if (!head) return;
    const target = viewIdentity(head, { mode, revisionId: revision, changeSetId });
    const choose = () => setChoice({ scope, documentId: head.document_id, mode, revisionId: revision, changeSetId });
    if (identity?.documentId === target.documentId && identity.viewedRevisionId === target.viewedRevisionId
      && identity.mode === target.mode) { choose(); return; }
    guardDraft(choose);
  };
  return { identity, document, result, evidence, loading: !!revisionId && loaded?.key !== key,
    explicit: !!chosen && chosen.revisionId === revisionId, retry:()=>refresh(n=>n+1),
    error: loaded?.key === key ? loaded.error : undefined, show,
    showCommitted: () => { if (head) show("committed", head.head_revision_id); } };
}
