import { useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useModalFocus } from "../../hooks/useModalFocus";
import { Icon } from "../ui/Icon";

interface OverlayProps {
  open: boolean;
  embedded?: boolean;
  title: string;
  description?: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
}

export function WorkspaceDrawer({ open, title, description, onClose, children, footer, embedded = false }: OverlayProps) {
  const ref = useRef<HTMLElement>(null);
  useModalFocus(open && !embedded, ref, onClose);
  if (!open) return null;
  if (embedded) return <section aria-label={title} className="ww-embedded-panel">
    <header className="ww-embedded-panel__header"><h2>{title}</h2>{description ? <p>{description}</p> : null}</header>
    <div className="ww-embedded-panel__body">{children}</div>
    {footer ? <footer>{footer}</footer> : null}
  </section>;
  return createPortal(
    <div className="ww-modal-layer fixed inset-0" role="presentation">
      <button tabIndex={-1} aria-label={`关闭${title}`} className="absolute inset-0 bg-[rgba(23,23,20,0.2)] backdrop-blur-[1px]" onClick={onClose} type="button" />
      <aside ref={ref} tabIndex={-1} aria-label={title} aria-modal="true" className="absolute inset-y-0 right-0 flex w-full max-w-[440px] flex-col border-l border-[var(--line)] bg-white shadow-2xl" role="dialog">
        <header className="flex min-h-[64px] items-start gap-3 border-b border-[var(--line)] px-5 py-4">
          <div className="min-w-0 flex-1">
            <h2 className="type-section-heading  text-[var(--ink)]">{title}</h2>
            {description ? <p className="mt-1 type-body  text-[var(--muted)]">{description}</p> : null}
          </div>
          <button aria-label="关闭" className="workspace-icon-button" onClick={onClose} type="button"><Icon name="x" size={17} /></button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto">{children}</div>
        {footer ? <footer className="border-t border-[var(--line)] bg-white px-5 py-3">{footer}</footer> : null}
      </aside>
    </div>, document.body
  );
}

export function WorkspaceDialog({ open, title, description, onClose, children, footer, embedded = false }: OverlayProps) {
  const ref = useRef<HTMLElement>(null);
  useModalFocus(open && !embedded, ref, onClose);
  if (!open) return null;
  if (embedded) return <section aria-label={title} className="ww-embedded-panel">
    <header className="ww-embedded-panel__header"><h2>{title}</h2>{description ? <p>{description}</p> : null}</header>
    <div className="ww-embedded-panel__body">{children}</div>
    {footer ? <footer>{footer}</footer> : null}
  </section>;
  return createPortal(
    <div className="ww-modal-layer fixed inset-0 flex items-center justify-center p-4 sm:p-8">
      <button tabIndex={-1} aria-label={`关闭${title}`} className="absolute inset-0 bg-[rgba(23,23,20,0.25)] backdrop-blur-[1px]" onClick={onClose} type="button" />
      <section ref={ref} tabIndex={-1} aria-label={title} aria-modal="true" className="relative flex max-h-[88dvh] w-full max-w-4xl flex-col overflow-hidden rounded-xl border border-[var(--line)] bg-white shadow-2xl" role="dialog">
        <header className="flex min-h-[64px] shrink-0 items-start gap-3 border-b border-[var(--line)] px-5 py-4">
          <div className="min-w-0 flex-1">
            <h2 className="type-section-heading  text-[var(--ink)]">{title}</h2>
            {description ? <p className="mt-1 type-body  text-[var(--muted)]">{description}</p> : null}
          </div>
          <button aria-label="关闭" className="workspace-icon-button" onClick={onClose} type="button"><Icon name="x" size={17} /></button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto">{children}</div>
        {footer ? <footer className="border-t border-[var(--line)] bg-white px-5 py-3">{footer}</footer> : null}
      </section>
    </div>, document.body
  );
}

export function InlineState({ title, detail, actionLabel, onAction, tone = "neutral" }: { title: string; detail: string; actionLabel?: string; onAction?: () => void; tone?: "neutral" | "error" | "info" }) {
  const toneClass = tone === "error" ? "border-red-200 bg-red-50 text-red-800" : tone === "info" ? "border-[var(--agent-border)] bg-[var(--agent-soft)] text-[var(--ink)]" : "border-[var(--line)] bg-[var(--subtle)] text-[var(--ink)]";
  return (
    <div className={`rounded-lg border p-4 ${toneClass}`} role={tone === "error" ? "alert" : "status"}>
      <p className="type-body ">{title}</p>
      <p className="mt-1 type-body  opacity-75">{detail}</p>
      {actionLabel && onAction ? <button className="workspace-button mt-3" onClick={onAction} type="button">{actionLabel}</button> : null}
    </div>
  );
}
