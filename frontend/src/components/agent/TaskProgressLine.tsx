import { useEffect, useState } from "react";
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
  return <span className="ww-typing">{letters.slice(0,count - 1).join("")}<span key={count}>{letters[count-1]}</span></span>;
}

export default function TaskProgressLine({task,line,links}: {
  task:ReturnType<typeof taskState>; line:ProgressItem; links?:FeatureLinks;
}) {
  const {translate,locale} = useI18n();
  const text = [translate(line.text),line.description].filter(Boolean).join(" · ");
  const saved = task.phase === "saved" && (!task.changeSetId || task.changeStatus === "committed");
  return <div className="ww-progress-line" data-i18n-skip data-sequence={line.sequence}>
    {task.running ? <span aria-hidden className="ww-progress-wave"><i/><i/><i/><i/></span> :
      saved ? <svg width="17" height="17" viewBox="0 0 18 18" aria-hidden className="ww-saved-mark">
        <path d="m3 9 4 4 8-9" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/>
      </svg> : null}
    <span className="sr-only" role={task.phase === "failed" ? "alert" : "status"} aria-atomic="true">{text}</span>
    <span><span aria-hidden>{task.running && line.animate
      ? <Reveal key={text} text={text}/> : text}</span>
      {saved && links?.features.map(({id,label,size},i) => <span key={id}>
        {i === 0 && (locale === "en" ? ". View " : "，可查看 ")}<button type="button" className="ww-feature-link" data-active={links.active === id}
          onPointerEnter={event => { if (event.pointerType === "mouse") links.highlight(id); }}
          onPointerLeave={event => { if (event.pointerType !== "touch") links.highlight(null); }}
          onFocus={event => { if (event.target.matches(":focus-visible")) links.highlight(id); }}
          onBlur={() => links.highlight(null)}
          onClick={() => links.highlight(links.active === id ? null : id)}>{label}</button>{i < links.features.length - 1 && (locale === "en" ? ", " : "、")}
        {links.features.length === 1 && size && <span> · {translate("外形尺寸")} {size}</span>}
      </span>)}
    </span>
  </div>;
}
