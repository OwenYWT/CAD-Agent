import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { ProgressItem } from "../../adapters/taskProgress";
import type { taskState } from "../../adapters/taskState";
import { useI18n } from "../../i18n/I18nContext";

export type FeatureLinks = {
  features: {id:string; label:string; size?:string}[];
  active: string | null;
  highlight: (id:string | null) => void;
};

function Reveal({text}: {text:string}) {
  const [count, setCount] = useState(1);
  useEffect(() => {
    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    const length = Array.from(text).length;
    let index = 1;
    const finish = () => { clearInterval(timer); setCount(length); };
    const timer = setInterval(() => {
      setCount(++index);
      if (index >= length) clearInterval(timer);
    }, Math.min(38, 1800 / length));
    media.addEventListener("change", finish);
    if (media.matches) finish();
    return () => { clearInterval(timer); media.removeEventListener("change", finish); };
  }, [text]);
  const letters = Array.from(text);
  if (count >= letters.length) return text;
  return <><span className="sr-only">{text}</span><span aria-hidden className="ww-typing">{letters.slice(0,count - 1).join("")}<span key={count}>{letters[count-1]}</span></span></>;
}

export default function TaskProgressLine({task,line,links,checkCount,hasRisk,children}: {
  task:ReturnType<typeof taskState>; line:ProgressItem; links?:FeatureLinks; checkCount:number; hasRisk:boolean; children?:ReactNode;
}) {
  const {translate,locale} = useI18n();
  const record = useRef<HTMLDetailsElement>(null);
  const [expanded, setExpanded] = useState(false);
  useLayoutEffect(() => {
    if (record.current && !task.running) record.current.open = false;
  }, [task.running, task.taskId]);
  const text = [translate(line.text),line.description].filter(Boolean).join(" · ");
  const saved = task.phase === "saved" && (!task.changeSetId || task.changeStatus === "committed");
  const Heading = children ? "summary" : "div";
  const heading = <Heading className="ww-progress-line" data-i18n-skip data-sequence={line.sequence}>
    {task.running ? <span aria-hidden className="ww-progress-wave"><i/><i/><i/><i/></span> :
      saved ? <svg width="17" height="17" viewBox="0 0 18 18" aria-hidden className="ww-saved-mark">
        <path d="m3 9 4 4 8-9" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/>
      </svg> : null}
    <span>
      <span role={task.phase === "failed" ? "alert" : "status"} aria-atomic="true">
        {task.retrying && <span className="type-caption">{translate("重试中")} · </span>}
        {task.running && line.animate ? <Reveal key={text} text={text}/> : text}
      </span>
      {checkCount ? <span className="ww-progress-checks">{translate("检查结果（")}{checkCount}{locale === "en" ? ")" : "）"}</span> : null}
      {hasRisk && <span className="ww-risk-notice" role="status">{translate("有检查风险待核对")}</span>}
    </span>
  </Heading>;
  return <div className="ww-progress">
    {children ? <details ref={record} className="ww-run-record"
      onToggle={event => setExpanded(event.currentTarget.open)}>
      {heading}
      {expanded && children}
    </details> : heading}
    {saved && links?.features.length ? <div className="ww-progress-links" data-i18n-skip>
      {locale === "en" ? "View " : "可查看 "}
      {links.features.map(({id,label,size},i) => <span key={id}>
        <button type="button" className="ww-feature-link" data-active={links.active === id}
          onPointerEnter={event => { if (event.pointerType === "mouse") links.highlight(id); }}
          onPointerLeave={event => { if (event.pointerType !== "touch") links.highlight(null); }}
          onFocus={event => { if (event.target.matches(":focus-visible")) links.highlight(id); }}
          onBlur={() => links.highlight(null)}
          onClick={() => links.highlight(links.active === id ? null : id)}>{label}</button>{i < links.features.length - 1 && (locale === "en" ? ", " : "、")}
        {links.features.length === 1 && size && <span> · {translate("外形尺寸")} {size}</span>}
      </span>)}
    </div> : null}
  </div>;
}
