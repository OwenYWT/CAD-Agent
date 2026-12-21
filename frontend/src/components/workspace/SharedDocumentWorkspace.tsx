import { BrandMark } from "../common/BrandMark";
import { LanguageSwitch } from "../../i18n/LanguageSwitch";
import { lazy, Suspense, useEffect, useState } from "react";
import { acceptDocumentReviewLink } from "../../services/clients/documents";
import { useCloudDocument } from "../../hooks/useCloudDocument";
import CloudDocumentPanel from "./CloudDocumentPanel";
import DocumentTaskPanel from "./DocumentTaskPanel";
import ChangeSetDialog from "../changes/ChangeSetDialog";

const Viewer3D = lazy(() => import("../Viewer3D"));
const DocumentSceneViewer = lazy(() => import("../viewer/DocumentSceneViewer"));

function SharedView({ id }: { id: string }) {
  const cloud = useCloudDocument(id);
  const [taskId,setTaskId] = useState<string | null>(() => new URLSearchParams(window.location.search).get("task"));
  const [reviewId,setReviewId] = useState<string | null>(null);
  const selectTask = (task: string) => {
    setTaskId(task);
    const url = new URL(window.location.href); url.searchParams.set("task",task);
    window.history.replaceState(null,"",url);
  };
  return <main className="ww-shared flex h-[100dvh] flex-col bg-white text-[var(--ink)]">
    <header className="workspace-header">
      <BrandMark showName={false}/>
      <strong>{cloud.document?.can_edit ? "协作编辑" : "共享审阅"}</strong>
      {cloud.document && <span className="ww-shared-version">{cloud.syncStatus === "synced" && cloud.connected ? "已提交版本" : "等待文档重新连接"}</span>}
      <a className="workspace-button ml-auto ww-share-home" href="/" aria-label="返回个人工作区">
        <span className="hidden sm:inline">返回个人工作区</span><span className="sm:hidden">返回</span>
      </a>
      <LanguageSwitch className="workspace-button ww-language-switch"/>
    </header>
    <div className="grid min-h-0 min-w-0 flex-1 grid-cols-1 overflow-auto md:grid-cols-[minmax(0,1fr)_360px] md:overflow-hidden">
      <div className={cloud.document ? "ww-share-preview" : "ww-share-preview col-span-full"}><Suspense fallback={<p role="status">正在加载模型…</p>}>
        {!cloud.document ? <div className="ww-share-empty" role={cloud.error ? "alert" : "status"}>
            {cloud.error || "正在读取云文档…"}
            {cloud.error && <button type="button" className="workspace-button" onClick={()=>window.location.reload()}>重新加载</button>}
          </div> : cloud.document.fcstd ? <DocumentSceneViewer key={id} documentId={id} revisionId={cloud.document.head_revision_id} selectedId={cloud.selectedId} onSelect={cloud.select} />
          : cloud.document.mesh?.url ? <Viewer3D stlUrl={cloud.document.mesh.url} />
          : <p className="ww-share-empty" role="status">当前共享版本暂无模型</p>}
      </Suspense></div>
      {cloud.document && <aside className="ww-share-panel">
        {taskId && cloud.document.can_edit ? <DocumentTaskPanel canCommit={cloud.document.can_commit === true && cloud.connected} headVersion={cloud.document.state_version} key={taskId} taskId={taskId} documentId={id} projectId={cloud.document.project_id} onReview={setReviewId} /> : null}
        <CloudDocumentPanel connection={cloud} onSubmitted={cloud.document?.can_edit ? selectTask : undefined}
          onReview={cloud.document?.can_edit ? setReviewId : undefined} onTask={cloud.document?.can_edit ? selectTask : undefined} />
      </aside>}
    </div>
    {cloud.document?.can_edit && reviewId && <ChangeSetDialog documentId={id} key={reviewId} open panelId={id} changeSetId={reviewId} onClose={() => setReviewId(null)} canCommit={cloud.document.can_commit === true && cloud.connected} />}
  </main>;
}

export default function SharedDocumentWorkspace() {
  const params = new URLSearchParams(window.location.search);
  const id = params.get("document") || "";
  const workspace = params.get("workspace") || "";
  const [token] = useState(() => new URLSearchParams(window.location.hash.slice(1)).get("invite"));
  const [ready, setReady] = useState(!token);
  const [attempt,retry] = useState(0);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!token || !id) return;
    let stopped = false;
    void acceptDocumentReviewLink(id, workspace, token).then(() => {
      if (!stopped) { window.history.replaceState(null, "", window.location.pathname + window.location.search); setReady(true); }
    }).catch((e: unknown) => { if (!stopped) setError(e instanceof TypeError || e instanceof DOMException
      ? "邀请接受状态未确认，请检查连接后重试" : e instanceof Error ? e.message : "邀请接受失败"); });
    return () => { stopped = true; };
  }, [id, workspace, token, attempt]);
  if (!id || !ready) return <main className="ww-auth-shell"><section className="ww-auth-status-card">
    <BrandMark size="login"/>
    <p role={error || !id ? "alert" : "status"}>{!id ? "共享地址缺少文档标识" : error || "正在接受项目审阅邀请…"}</p>
    {error && <button type="button" className="workspace-button" onClick={()=>{setError("");retry(n=>n+1);}}>重试</button>}
    <a className="workspace-button" href="/">返回个人工作区</a></section></main>;
  return <SharedView id={id} />;
}
