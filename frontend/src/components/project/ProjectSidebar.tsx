import { useCallback, useEffect, useRef, useState } from "react";
import type { AuthUser } from "../../auth";
import { deleteHistoryProject } from "../../services/clients/documents";
import { listHistoryProjects, restoreHistoryProject } from "../../services/clients/history";
import { useSessionStore } from "../../stores/sessionStore";
import type { HistoryProject } from "../../types/engineering";
import { Icon } from "../ui/Icon";
import { AccountPanel } from "../AccountPanel";
import { BrandMark } from "../common/BrandMark";
import PanelTabs from "../PanelTabs";
import { useI18n } from "../../i18n/I18nContext";
import { guardDraft } from "../../stores/draftGuard";

interface ProjectSidebarProps {
  collapsed: boolean;
  mobileOpen: boolean;
  onCollapse: () => void;
  onMobileClose: () => void;
  onNavigate: (view: string) => void;
  user?: AuthUser;
  onLogout?: () => void;
  onUserUpdate?: (user: AuthUser) => void;
  onNewProject?: () => void;
  onSettings?: () => void;
}

const PAGE_SIZE = 12;

export default function ProjectSidebar({ collapsed, mobileOpen, onCollapse, onMobileClose, onNavigate, user, onLogout, onUserUpdate, onNewProject, onSettings }: ProjectSidebarProps) {
  const { locale, translate } = useI18n();
  const language = locale === "zh" ? "zh-CN" : "en-US";
  const [history, setHistory] = useState<HistoryProject[]>([]);
  const [status, setStatus] = useState<"idle" | "loading" | "error">("loading");
  const [error, setError] = useState("");
  const loadSession = useSessionStore((state) => state.loadSession);
  const applyDurableSnapshot = useSessionStore((state) => state.applyDurableSnapshot);

  const [hasMore, setHasMore] = useState(false);
  const inflight = useRef<AbortController | null>(null);
  const restoring = useRef<AbortController | null>(null);
  useEffect(() => () => restoring.current?.abort(), [user?.id]);
  const cancelLoad = useCallback(() => inflight.current?.abort(), []);
  const load = useCallback((before?: HistoryProject) => {
    cancelLoad();
    const controller = new AbortController();
    inflight.current = controller;
    return listHistoryProjects(PAGE_SIZE + 1, before, controller.signal).then(rows => {
      if (controller.signal.aborted) return;
      const page = rows.slice(0, PAGE_SIZE);
      setHistory(previous => {
        if (!before) return page;
        const ids = new Set(previous.map(item => item.id));
        return [...previous, ...page.filter(item => !ids.has(item.id))];
      });
      setHasMore(rows.length > PAGE_SIZE);
      setStatus("idle");
    }).catch((reason: unknown) => {
      if (controller.signal.aborted) return;
      setError(reason instanceof Error ? reason.message : "历史项目加载失败");
      setStatus("error");
    });
  }, [cancelLoad]);

  useEffect(() => {
    void load();
    return cancelLoad;
  }, [load, cancelLoad]);

  const reload = (before?: HistoryProject) => {
    setStatus("loading");
    void load(before);
  };

  const restore = (id: string) => guardDraft(() => { void restoreSelectedProject(id); });
  const restoreSelectedProject = async (id: string) => {
    restoring.current?.abort();
    const controller = new AbortController();
    restoring.current = controller;
    const {ownerId, sessionId, activePanelId, panels} = useSessionStore.getState();
    const baseline = panels.find(panel => panel.id === activePanelId)?.baselineVersion;
    // Observe every transition, including switching away and back before
    // the history response arrives. A new submission also advances baselineVersion.
    const unsubscribe = useSessionStore.subscribe(state => {
      if (state.ownerId !== ownerId || state.sessionId !== sessionId || state.activePanelId !== activePanelId ||
          state.panels.find(panel => panel.id === activePanelId)?.baselineVersion !== baseline) {
        controller.abort();
        if (restoring.current === controller) setStatus("idle");
      }
    });
    controller.signal.addEventListener("abort", unsubscribe, {once: true});
    const isCurrent = () => !controller.signal.aborted && restoring.current === controller;
    setStatus("loading");
    try {
      const project = await restoreHistoryProject(id, controller.signal);
      if (!isCurrent()) return;
      if (project.sessionId !== id) throw new Error("项目身份不匹配");
      unsubscribe();
      loadSession(project.sessionId, project.panels);
      project.panels.forEach((panel) => {
        if (panel.taskSnapshot) applyDurableSnapshot(panel.taskSnapshot, panel.id);
      });
      onNavigate("mechanical");
      onMobileClose();
      setStatus("idle");
    } catch (reason) {
      if (!isCurrent()) return;
      setError(reason instanceof Error ? reason.message : "项目恢复失败");
      setStatus("error");
    } finally {
      unsubscribe();
      if (restoring.current === controller) restoring.current = null;
    }
  };

  const remove = async (event: React.MouseEvent, id: string) => {
    event.stopPropagation();
    if (!window.confirm("确认删除这个历史项目？")) return;
    try {
      await deleteHistoryProject(id);
      setHistory((items) => items.filter((item) => item.id !== id));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "项目删除失败");
      setStatus("error");
    }
  };

  return (
    <>
      {mobileOpen ? <button aria-label="关闭项目导航" className="fixed inset-0 z-[94] bg-black/25 xl:hidden" onClick={onMobileClose} type="button" /> : null}
      <aside className={`workspace-sidebar ${collapsed ? "workspace-sidebar--collapsed" : ""} ${mobileOpen ? "workspace-sidebar--mobile-open" : ""}`}>
        <div className="ww-sidebar-brand">
          <BrandMark nameClassName="type-section-heading tracking-[-0.02em]" showName={!collapsed} />
          <button aria-label={collapsed ? "展开侧栏" : "折叠侧栏"} className="workspace-icon-button ww-sidebar-collapse-control ml-auto" onClick={onCollapse} type="button"><Icon name="sidebar" size={18} /></button>
          <button aria-label="关闭项目导航" className="workspace-icon-button ww-sidebar-mobile-close ml-auto" onClick={onMobileClose} type="button"><Icon name="x" size={16} /></button>
        </div>
        <div className="ww-sidebar-scroll">
          {onNewProject ? <button className="ww-new-creation" onClick={() => { onNewProject(); onMobileClose(); }} title={collapsed ? "新建设计" : undefined} type="button"><Icon name="compose" size={18} /><span>新建设计</span></button> : null}
        {!collapsed ? <div className="ww-sidebar-section">
          <p className="ww-sidebar-heading">最近对话</p>
          <PanelTabs onSelect={() => { onNavigate("mechanical"); onMobileClose(); }} />
        </div> : null}
        <div className="ww-sidebar-history">
          {!collapsed && (history.length > 0 || status !== "idle") ? <div className="ww-sidebar-heading">
            <span>历史项目</span>
            <button aria-label="刷新历史" className="workspace-icon-button" onClick={() => reload()} type="button"><Icon name="rotate" size={15} /></button>
          </div> : null}
          {status === "loading" && !collapsed ? <p className="px-2 py-3 type-body text-[var(--muted)]">正在加载…</p> : null}
          {status === "error" && !collapsed ? <div className="px-2 py-3 type-body text-red-700"><p data-i18n-skip>{error}</p><button className="mt-2 underline" onClick={() => reload()} type="button">重试</button></div> : null}

          {!collapsed && history.map(item => {
            const updated = new Date(item.updatedAt);
            const timestamp = updated.toLocaleString(language, {dateStyle:"short", timeStyle:"short"});
            return <div className="ww-history-row" key={item.id}>
              <button className="ww-history-open" onClick={() => void restore(item.id)} type="button"
                title={`${item.name} · ${timestamp} · ${item.id.slice(0, 8)}`} data-i18n-skip>
                <span className="truncate">{item.name}</span>
                <time dateTime={item.updatedAt} aria-hidden="true">
                  {updated.toLocaleDateString(language, {month:"numeric", day:"numeric"})}
                </time>
                <span className="sr-only">{timestamp} · {item.id.slice(0, 8)}</span>
              </button>
              <button aria-label={translate(`删除项目：${item.name}`)} className="workspace-icon-button ww-history-delete"
                onClick={event => void remove(event, item.id)} type="button"><Icon name="trash" size={15} /></button>
            </div>;
          })}
          {!collapsed && hasMore ? <button className="workspace-button" type="button" disabled={status === "loading"} onClick={() => reload(history.at(-1))}>加载更多历史项目</button> : null}
        </div>
        </div>
        <div className="ww-sidebar-utilities">
        {!collapsed && status === "idle" && history.length === 0 ? <button className="workspace-nav-item" type="button" onClick={() => reload()}><Icon name="history" size={17}/><span>刷新历史</span></button> : null}
        {onSettings ? <button className="workspace-nav-item mt-2" onClick={() => { onSettings(); onMobileClose(); }} title={collapsed ? "设置" : undefined} type="button"><Icon name="settings" size={16} /><span>设置</span></button> : null}
        </div>
        {user && onLogout && onUserUpdate ? <div className="ww-sidebar-footer"><div className="ww-sidebar-user-copy">{user.registered_via === "auth_disabled" ? <span>{translate(user.phone)}</span> : <span data-i18n-skip>{user.phone}</span>}<small>{user.is_admin ? "管理员" : "工作区成员"}</small></div><AccountPanel onLogout={onLogout} onUserUpdate={onUserUpdate} user={user} /></div> : null}
      </aside>
    </>
  );
}
