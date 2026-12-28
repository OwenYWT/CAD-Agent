import assert from "node:assert/strict";
import test from "node:test";
import { buildTaskRetry } from "../src/adapters/taskRetry.ts";
import type { DurableTaskSnapshot } from "../src/types/index.ts";

const context = {source_channel: "session_websocket", rule: "explicit_ui_intent"};
const key = "owner:parent:retry";
function original(operation_context: DurableTaskSnapshot["request_payload"]["operation_context"]) {
  return {id: "parent", kind:"mcad.agent.v2.generate", request_payload:{operation_context}} as DurableTaskSnapshot;
}

test("a chat retry uses the current choice, not the historical default", () => {
  for (const originalMode of [true, false]) {
    const snapshot = original(originalMode ? context : {...context, acceptance_enabled:false});
    const before = structuredClone(snapshot);
    const same = buildTaskRetry(key, snapshot, originalMode);
    const switched = buildTaskRetry(key, snapshot, !originalMode);
    assert.equal(same.acceptance_enabled, originalMode);
    assert.equal(same.idempotency_key, key);
    assert.equal(switched.acceptance_enabled, !originalMode);
    assert.notEqual(switched.idempotency_key, same.idempotency_key);
    assert.deepEqual(buildTaskRetry(key, snapshot, !originalMode), switched);
    assert.deepEqual(snapshot, before);
  }
});

test("a recovered question carries the answer and the selected mode together", () => {
  const reply = {question_id:"a".repeat(64), answer:"底板加厚到 3 mm"};
  const body = buildTaskRetry(key, original({...context, rule:"legacy_editable_base_present"}), false, reply);
  assert.equal(body.acceptance_enabled, false);
  assert.equal(body.question_id, reply.question_id);
  assert.equal(body.answer, reply.answer);
});

test("non-chat retries never request a change in validation", () => {
  for (const other of [null, {source_channel:"rest"}, {...context, rule:"explicit_modify_part"},
    {...context, native_import:{}}, {...context, work_order:{}}]) {
    assert.deepEqual(buildTaskRetry(key, original(other), false), {idempotency_key:key});
  }
});
