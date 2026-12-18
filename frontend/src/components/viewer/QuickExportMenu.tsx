import { useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { Artifact } from "../../types/engineering";
import { downloadEngineeringArtifact } from "../../services/clients/downloads";
import { Icon } from "../ui/Icon";

export type QuickExportTarget = {
  scope:string;
  files:Artifact[];
  unavailable:string;
  canExport:boolean | undefined;
};

export default function QuickExportMenu({target}:{target:QuickExportTarget}) {
  const {files,canExport,unavailable} = target;
  const reason = unavailable || (canExport === false ? "暂无导出权限" : !canExport ? "暂时无法确认导出权限"
    : files.length === 0 ? "当前版本暂无文件" : "");
  const [opened,setOpened] = useState(false);
  const [container,setContainer] = useState<HTMLElement | null>(null);
  const show = (fromEnd = false) => {
    last.current = fromEnd;
    setContainer(trigger.current?.closest("dialog") || document.body);
    setOpened(true);
  };
  const [active,setActive] = useState("");
  const [error,setError] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const download = useRef<AbortController|null>(null);
  const id = useId();
  const last = useRef(false);
  const close = (restore:boolean) => {
    setOpened(false);
    if (restore) trigger.current?.focus({preventScroll:true});
  };

  // The owner keys this component by task, permissions, visible version and files.
  useLayoutEffect(() => () => download.current?.abort(), []);
  useLayoutEffect(() => {
    const popup = menu.current;
    const anchor = trigger.current;
    if (!opened || !popup || !anchor) return;
    const place = () => {
      const rect = anchor.getBoundingClientRect();
      if (window.innerWidth <= 520) {
        popup.style.removeProperty("left");
        popup.style.removeProperty("top");
        popup.style.removeProperty("max-height");
        return;
      }
      const below = window.innerHeight - rect.bottom - 14;
      const above = rect.top - 14;
      const upwards = below < popup.scrollHeight && above > below;
      popup.style.maxHeight = Math.max(80,upwards ? above : below) + "px";
      popup.style.left = Math.max(8,Math.min(rect.right,window.innerWidth-8) - popup.offsetWidth) + "px";
      popup.style.top = Math.max(8,upwards ? rect.top - popup.offsetHeight - 6 : rect.bottom + 6) + "px";
    };
    const outside = (event:Event) => {
      const node = event.target as Node;
      if (!popup.contains(node) && !anchor.contains(node)) close(false);
    };
    const keys = (event:KeyboardEvent) => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(true); }
    };
    place();
    const observer = new ResizeObserver(place);
    observer.observe(popup);
    const items = popup.querySelectorAll("button");
    items[last.current ? items.length-1 : 0]?.focus({preventScroll:true});
    window.addEventListener("resize",place);
    document.addEventListener("scroll",place,true);
    document.addEventListener("focusin",outside);
    document.addEventListener("pointerdown",outside);
    document.addEventListener("keydown",keys);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize",place);
      document.removeEventListener("scroll",place,true);
      document.removeEventListener("focusin",outside);
      document.removeEventListener("pointerdown",outside);
      document.removeEventListener("keydown",keys);
    };
  },[opened,container]);

  const start = async (file:Artifact) => {
    if (download.current || reason) return;
    const request = new AbortController();
    download.current = request;
    setActive(file.id);
    setError("");
    try {
      await downloadEngineeringArtifact(file.url,file.name,{
        binaryModel:true,signal:AbortSignal.any([request.signal,AbortSignal.timeout(60000)]),
        current:()=>download.current === request && !request.signal.aborted && !!canExport && !reason,
      });
      if (menu.current) close(true);
    } catch {
      if (!request.signal.aborted) {
        setError("下载失败，请检查网络和权限后重试");
        show();
      }
    } finally {
      download.current = null;
      if (!request.signal.aborted) setActive("");
    }
  };

  return <>
    <button ref={trigger} type="button" className="ww-inline-model-action ww-quick-export"
      aria-label="快捷导出" aria-expanded={opened} aria-controls={opened ? id : undefined} aria-haspopup="menu"
      title={reason || "快捷导出"} disabled={!!reason} aria-describedby={reason ? id + "-reason" : undefined}
      onKeyDown={event=>{
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault(); show(event.key === "ArrowUp");
        }
      }}
      onClick={()=>opened ? close(false) : show()}>
      <Icon name="download" size={16}/><span>{active ? "下载中" : "导出"}</span><Icon name="chevron-down" size={13}/>
    </button>
    {reason && <span id={id + "-reason"} className="ww-export-reason">{reason}</span>}
    {opened && !reason && createPortal(<div id={id} ref={menu} className="ww-quick-menu" role="menu" aria-label="选择导出文件"
      onKeyDown={event=>{
        const items = Array.from(event.currentTarget.querySelectorAll("button"));
        const at = items.indexOf(document.activeElement as HTMLButtonElement);
        const index = {ArrowDown:(at+1)%items.length,ArrowUp:(at+items.length-1)%items.length,Home:0,End:items.length-1}[event.key];
        if (index !== undefined) {event.preventDefault();items[index].focus();}
        if (event.key === "Tab") close(true);
      }}>
      {files.map(item=><button type="button" role="menuitem" tabIndex={-1} key={item.id} aria-disabled={!!active}
        title={item.name} onClick={()=>void start(item)}>
        <strong>{item.format==="VISUAL_RENDER" ? "PNG" : item.format}</strong>
        {item.format === "VISUAL_RENDER" && <small>验证视图</small>}
        <span data-i18n-skip className="ww-export-filename">{item.name}</span>
        {active===item.id && <span role="status">下载中</span>}
      </button>)}
      {error && <p role="alert">{error}</p>}
    </div>,container || document.body)}
  </>;
}
