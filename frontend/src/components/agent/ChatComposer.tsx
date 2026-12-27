import { useLayoutEffect, useRef, type ReactNode, type RefObject } from "react";
import { Icon } from "../ui/Icon";

interface ChatComposerProps {
  label: string;
  submitLabel: string;
  placeholder: string;
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  tools?: ReactNode;
  acceptance?: {enabled: boolean; onChange: (enabled: boolean) => void};
  disabled?: boolean;
  sendDisabled?: boolean;
  onStop?: () => void;
  stopDisabled?: boolean;
  autoFocus?: boolean;
  maxLength?: number;
  inputRef?: RefObject<HTMLTextAreaElement | null>;
}

export default function ChatComposer({
  label, submitLabel, placeholder, value, onChange, onSubmit, tools, acceptance, disabled,
  sendDisabled, onStop, stopDisabled, autoFocus, maxLength = 4000, inputRef,
}: ChatComposerProps) {
  const localRef = useRef<HTMLTextAreaElement>(null);
  const field = inputRef ?? localRef;
  useLayoutEffect(() => {
    const input = field.current;
    if (!input) return;
    input.style.height = "auto";
    input.style.height = `${input.scrollHeight}px`;
  }, [value, field]);

  const length = Array.from(value).length;
  const overLimit = length > maxLength;
  const canSend = !overLimit && Boolean(value.trim()) && !disabled && !sendDisabled && !onStop;
  return (
    <form className="ww-chat-composer" onSubmit={event => { event.preventDefault(); if (canSend) onSubmit(); }}>
      <textarea ref={field} rows={1} aria-label={label} placeholder={placeholder} autoFocus={autoFocus}
        aria-invalid={overLimit} disabled={disabled} value={value} onChange={event => onChange(event.target.value)}
        onKeyDown={event => {
          if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
          event.preventDefault();
          if (canSend) onSubmit();
        }} />
      {length > 0 && <div className="type-caption px-2 text-right tabular-nums" role="status">
        {overLimit && <span className="text-red-700">内容已保留，请缩短后发送。</span>} {length} / {maxLength}
      </div>}
      <div className="ww-chat-composer-tools">
        {tools}
        {acceptance && <button type="button" role="switch" aria-checked={acceptance.enabled}
          className="ww-chat-acceptance" disabled={disabled}
          title={acceptance.enabled ? "本次将独立规划验收条件，并在建模后复核。" : "本次不做独立验收，仍检查 CAD 和文件有效性。"}
          onClick={() => acceptance.onChange(!acceptance.enabled)}>
          <span aria-hidden="true" className="ww-switch-track" />验收
        </button>}
        {onStop ? <button type="button" className="ww-chat-send" aria-label="取消任务" title="取消任务" disabled={stopDisabled} onClick={onStop}><Icon name="stop" size={16}/></button>
          : <button type="submit" className="ww-chat-send" aria-label={submitLabel} title={submitLabel} disabled={!canSend}><Icon name="arrow-up" size={19}/></button>}
      </div>
    </form>
  );
}
