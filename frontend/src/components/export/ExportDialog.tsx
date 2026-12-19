import { useLayoutEffect,useRef,useState } from "react";
import { downloadEngineeringArtifact } from "../../services/clients/downloads";
import type { ExportJob } from "../../types/engineering";
import { InlineState, WorkspaceDialog } from "../common/WorkspaceOverlay";
import { Icon } from "../ui/Icon";

interface ExportDialogProps {
  open: boolean;
  embedded?: boolean;
  jobs: ExportJob[];
  onClose: () => void;
  viewLabel?: string;
  canExport?: boolean;
}

export default function ExportDialog({ open, embedded = false, jobs, onClose, viewLabel, canExport = true }: ExportDialogProps) {
  const [active, setActive] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const pending = useRef<AbortController|null>(null);
  useLayoutEffect(() => () => pending.current?.abort(),[open,canExport]);
  const download = async (job: ExportJob) => {
    if (!canExport || !job.artifact || pending.current) return;
    const request = new AbortController();
    pending.current = request;
    setActive(job.id);
    setDownloadError(null);
    try {
      await downloadEngineeringArtifact(job.artifact.url, job.artifact.name,{signal:AbortSignal.any([request.signal, AbortSignal.timeout(60000)])});
    } catch (reason) {
      if (!request.signal.aborted) setDownloadError(reason instanceof TypeError || reason instanceof DOMException
        ? "下载失败，请检查网络和权限后重试" : reason instanceof Error ? reason.message : "文件下载失败");
    } finally {
      pending.current = null;
      setActive(null);
    }
  };

  return (
    <WorkspaceDialog embedded={embedded}
      description={viewLabel || "只显示当前查看版本实际提供的文件。"}
      footer={<div className="flex justify-end"><button className="workspace-button" onClick={onClose} type="button">完成</button></div>}
      onClose={onClose}
      open={open}
      title="导出工程产物"
    >
      <div className="space-y-5 p-5">
        <section>
          <h3 className="mb-2 type-section-heading  text-[var(--muted)]">本地产物</h3>
          {downloadError ? <div className="mb-4 rounded-lg border border-red-200 bg-red-50 px-3 py-2 type-body text-red-800" role="alert">{downloadError}</div> : null}
          {!canExport ? <InlineState detail="当前账号可查看模型，没有导出权限。" title="无法导出" /> : jobs.length ? (
            <div className="divide-y divide-[var(--line)] overflow-hidden rounded-lg border border-[var(--line)]">
              {jobs.map((job) => (
                <div className="flex min-h-[66px] items-center gap-3 px-4 py-3" key={job.id}>
                  <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg bg-[var(--subtle)] text-[var(--muted)]"><Icon name={job.format === "ZIP" ? "layers" : "file"} size={17} /></span>
                  <div className="min-w-0 flex-1"><p className="type-body  text-[var(--ink)]">{job.label}</p><p className="mt-0.5 truncate type-caption text-[var(--faint)]">{job.artifact?.name || job.limitation}</p></div>
                  <button className={`workspace-button ${job.status === "available" ? "workspace-button--primary" : ""}`} disabled={job.status !== "available" || !!active} onClick={() => void download(job)} type="button">{active === job.id ? "下载中" : job.status === "available" ? "下载" : "不可用"}</button>
                </div>
              ))}
            </div>
          ) : <InlineState detail="完成一次成功生成后，这里只会列出后端实际返回的文件。" title="当前版本暂无文件" />}
        </section>

      </div>
    </WorkspaceDialog>
  );
}
