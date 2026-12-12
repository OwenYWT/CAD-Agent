import { useState } from "react";
import { PartReferences, type DesignPartReferences } from "../DesignBriefPanel";

export default function DesignAnswer({question, references, disabled, onAnswer}: {
  question: string; references?: DesignPartReferences; disabled: boolean; onAnswer: (answer: string) => void;
}) {
  const [answer, setAnswer] = useState("");
  return <form className="ww-agent-confirmation" onSubmit={event => {
    event.preventDefault();
    if (answer.trim() && !disabled) onAnswer(answer.trim());
  }}>
    <PartReferences items={references}/>
    <label>{question}<textarea aria-label="回答设计问题" value={answer} maxLength={4000}
      onChange={event => setAnswer(event.target.value)} /></label>
    <button className="workspace-button workspace-button--primary" type="submit"
      disabled={disabled || !answer.trim()}>回答并继续</button>
  </form>;
}
