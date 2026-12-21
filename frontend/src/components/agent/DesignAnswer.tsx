import { useState } from "react";
import { PartReferences, type DesignPartReferences } from "../DesignBriefPanel";

export default function DesignAnswer({question, references, disabled, onAnswer}: {
  question: string; references?: DesignPartReferences; disabled: boolean; onAnswer: (answer: string) => void;
}) {
  const [answer, setAnswer] = useState("");
  const tooLong = Array.from(answer).length > 4000;
  return <form className="ww-agent-confirmation" onSubmit={event => {
    event.preventDefault();
    if (answer.trim() && !disabled && !tooLong) onAnswer(answer.trim());
  }}>
    <PartReferences items={references}/>
    <label>{question}<textarea aria-label="回答设计问题" value={answer} aria-invalid={tooLong}
      onChange={event => setAnswer(event.target.value)} /></label>
    {tooLong && <p role="alert">内容已保留，请缩短后发送。</p>}
    <button className="workspace-button workspace-button--primary" type="submit"
      disabled={disabled || tooLong || !answer.trim()}>回答并继续</button>
  </form>;
}
