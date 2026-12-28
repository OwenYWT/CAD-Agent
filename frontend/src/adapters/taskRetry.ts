import type { DurableTaskSnapshot } from "../types";

export type RetryAnswer = { question_id: string; answer: string };
export type TaskRetryRequest = {
  idempotency_key: string;
  acceptance_enabled?: boolean;
} & Partial<RetryAnswer>;

export function canSelectRetryAcceptance(snapshot: DurableTaskSnapshot | null | undefined) {
  const context = snapshot?.request_payload.operation_context;
  return context?.source_channel === "session_websocket"
    && typeof context.rule === "string"
    && ["explicit_ui_intent", "legacy_empty_panel", "legacy_editable_base_present"].includes(context.rule)
    && context.native_import == null && context.work_order == null;
}

export function buildTaskRetry(
  key: string, snapshot: DurableTaskSnapshot, enabled: boolean, reply?: RetryAnswer,
): TaskRetryRequest {
  if (!canSelectRetryAcceptance(snapshot)) return {idempotency_key: key, ...reply};
  const original = snapshot.request_payload.operation_context?.acceptance_enabled !== false;
  // Preserve the old key for an identical request, including an unacknowledged
  // retry sent before the upgrade. A different choice is a different request.
  return {
    idempotency_key: enabled === original ? key : `${key}:acceptance-${enabled ? "on" : "off"}`,
    acceptance_enabled: enabled,
    ...reply,
  };
}
