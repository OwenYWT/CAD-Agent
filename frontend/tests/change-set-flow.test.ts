import assert from "node:assert/strict";
import test from "node:test";

import { adaptDurableChangeSet } from "../src/adapters/changeSetAdapter.ts";
import { reviewFeatureId } from "../src/adapters/previewExport.ts";
import type { DurableChangeSetDetail } from "../src/types/engineering.ts";


test("a design-only candidate distinguishes CAD integrity from engineering acceptance", () => {
  const detail = durableDetail();
  detail.validation_summary = {
    status: "passed", scope: "cad_integrity", acceptance_status: "not_requested",
    gates: [{gate: "geometry", mode: "required", outcome: "passed"}],
  };
  const result = adaptDurableChangeSet(detail, "panel-1");
  assert.match(result.validation.summary, /未验收/);
  assert.equal(result.validation.acceptanceStatus, "not_requested");
  detail.validation_summary.gates = [{gate: "geometry", mode: "required", outcome: "failed"}];
  const failed = adaptDurableChangeSet(detail, "panel-1");
  assert.equal(failed.validation.status, "fail");
  assert.match(failed.validation.summary, /未通过/);
});

function durableDetail(): DurableChangeSetDetail {
  return {
    id: "change-1",
    project_id: "project-1",
    branch_id: "branch-1",
    branch_name: "main",
    base_revision_id: "revision-1",
    base_revision_number: 1,
    base_content_hash: "a".repeat(64),
    base_manifest: { schema_version: "mcad-revision-manifest.v1" },
    candidate_revision_id: "revision-2",
    candidate_revision_number: 2,
    candidate_content_hash: "b".repeat(64),
    candidate_manifest: {
      schema_version: "mcad-revision-manifest.v1",
      executions: [{
        step_key: "model",
        source_sha256: "c".repeat(64),
      }],
    },
    source_workflow_run_id: "workflow-1",
    objective: "将宽度改为 24 mm",
    change_summary: {
      modified_object_count: 1,
      parameter_changes: [{
        parameter_id: "width",
        label: "宽度",
        before: 20,
        after: 24,
        unit: "mm",
      }],
    },
    validation_summary: {
      status: "passed",
      issue_count: 0,
      gates: [{
        gate: "geometry",
        mode: "required",
        outcome: "passed",
        evidence_id: "geometry-evidence",
        evidence_hash: "e".repeat(64),
      }],
    },
    risk_summary: {
      status: "attention_required",
      issue_count: 1,
      items: [{
        gate: "dfm",
        outcome: "failed",
        evidence_id: "dfm-evidence",
        issues: ["最小壁厚不足"],
        violations: [{ rule_id: "min-wall" }],
      }],
    },
    status: "pending_review",
    workflow_status: "waiting_confirmation",
    created_at: "2026-07-30T12:00:00Z",
    updated_at: "2026-07-30T12:01:00Z",
    base_artifacts: [],
    candidate_artifacts: [{
      id: "artifact-1",
      revision_id: "revision-2",
      artifact_kind: "step",
      filename: "result.step",
      content_type: "model/step",
      size_bytes: 100,
      sha256: "d".repeat(64),
      download_url: "https://objects.example/result.step?signature=real",
      created_at: "2026-07-30T12:01:00Z",
    }],
    audit_log: [{
      id: "audit-1",
      action: "change_set.evidence_updated",
      payload: { status: "pending_review" },
      occurred_at: "2026-07-30T12:01:00Z",
    }],
    agent_events: [{
      sequence: 17,
      event_type: "agent.repair.source_generated",
      payload: { repair_step_key: "repair-model-main-01" },
      occurred_at: "2026-07-30T12:00:30Z",
      projection: {
        stage: "repair",
        label: "自动修复",
        status: "success",
        message: "自动修复代码已生成",
        step_key: "repair-model-main-01",
      },
    }],
  };
}


test("native review separates measurements and incomplete checks from the model diff", () => {
  const detail = durableDetail();
  const base = adaptDurableChangeSet(detail, "panel-1");
  assert.equal(base.validation.nativeReview, undefined);
  detail.validation_summary.native_review = {
    schema_version: "freecad-review.v1", comparable: true, unverified: ["载荷"], omitted_objects: 3,
    objects: [{ object: "Pad", change: "modified", fields: ["shape"],
      before: { bounds_mm: { min: [0, 0, 0], max: [20, 4, 3] } },
      after: { bounds_mm: { min: [0, 0, 0], max: [24, 4, 3] } },
      parameters: [{ id: "Pad.Length", before: 20, after: 24, unit_before: "mm", unit_after: "mm" }],
      constraint_changes: [{index:2, type:"Angle", before:Math.PI/2, after:Math.PI}] }],
    checks: [{ id: "keep", kind: "overall_dimension", condition: "高度不变", outcome: "passed",
        measured: [3], comparison: { op: "eq", unit: "mm", value: 3, tolerance_minus: 0.1, tolerance_plus: 0.2 } },
      { id: "gap", condition: "配合", outcome: "absent", measured: [null] },
      { id: "hole", kind: "feature_pattern", pattern: {feature:"bore", diameter:6}, condition:"孔径",
        outcome: "passed", measured:[1], comparison:{op:"eq",unit:"count",value:1} },
      { id:"group", kind:"hole_count", condition:"一组孔", hole_group_id:"a",
        outcome:"passed", measured:[2], comparison:{op:"eq",unit:"count",value:2} }],
  };
  const result = adaptDurableChangeSet(detail, "panel-1");
  const review = result.validation.nativeReview!;
  assert.equal(review.objects[0].before, "20 × 4 × 3 mm");
  assert.equal(review.objects[0].after, "24 × 4 × 3 mm");
  assert.equal(review.objects[0].parameters[0].after, "24 mm");
  assert.deepEqual(review.objects[0].parameters[1], {id:"Angle [2]", before:"90°", after:"180°"});
  assert.equal(review.omittedObjects, 3);
  assert.equal(review.checks[0].actual, "3 mm");
  assert.match(review.checks[0].expected, /−0.1 \/ \+0.2/);
  assert.equal(review.checks[3].measuredLabel, "本组实测");
  assert.equal(review.checks[3].actual, "2");
  assert.equal(review.checks[1].outcome, "indeterminate");
  assert.equal(review.checks[1].actual, "");
  assert.equal(review.checks[2].actual, "满足");
  assert.match(review.checks[2].expected, /6 mm/);
  assert.deepEqual(review.unverified, ["载荷"]);
  assert.equal(result.validation.status, base.validation.status);
  detail.validation_summary.native_review = { schema_version: "future" };
  assert.equal(adaptDurableChangeSet(detail, "panel-1").validation.nativeReview, undefined);
});

test("review locates a moved feature without inferring its position from partial bounds", () => {
  const detail = durableDetail();
  const before = { bounds_mm: { min: [32, 14, -1], max: [40, 22, 6] } };
  const after = { bounds_mm: { min: [38, 14, -1], max: [46, 22, 6] } };
  const change = { object: "Tool", change: "modified", fields: ["global_placement"], parameters: [], before, after };
  detail.validation_summary.native_review = {
    schema_version: "freecad-review.v1", comparable: true, unverified: [], checks: [],
    objects: [change, { ...change, object: "Same", after: before },
      { ...change, object: "Absent", before: null },
      { ...change, object: "Invalid", after: { bounds_mm: { min: [1, 1, 1], max: [0, 0, 0] } } }],
  };
  const { objects } = adaptDurableChangeSet(detail, "panel-1").validation.nativeReview!;
  assert.deepEqual(objects[0].bounds, after.bounds_mm);
  assert.equal(objects[3].bounds, undefined);
  assert.equal(objects[0].before, objects[0].after);
  assert.equal(objects[0].centerChange, "(36, 18, 2.5) mm → (42, 18, 2.5) mm");
  assert.ok(objects.slice(1).every(row => row.centerChange === undefined));
});

test("review highlights only a unique visible feature of this document and revision", () => {
  const frame = {kind: "native" as const, documentId: "d", revisionId: "r", featureIds: ["p"], kernelNames:["Pad"]};
  assert.equal(reviewFeatureId(frame, "d", "r", "Pad"), "p");
  assert.equal(reviewFeatureId(frame, "d", "old", "Pad"), undefined);
  assert.equal(reviewFeatureId(frame, "other", "r", "Pad"), undefined);
  assert.equal(reviewFeatureId({...frame, featureIds:["p","q"], kernelNames:["Pad","Pad"]}, "d", "r", "Pad"), undefined);
  assert.equal(reviewFeatureId({...frame, featureIds:["p","p"], kernelNames:["Pad","Box"]}, "d", "r", "Pad"), undefined);
  assert.equal(reviewFeatureId({kind: "stl",url:"old"}, "d", "r", "Pad"), undefined);
});

test("durable Change Set UI is derived only from persisted evidence", () => {
  const result = adaptDurableChangeSet(durableDetail(), "panel-1");

  assert.equal(result.source, "durable");
  assert.equal(result.reviewStatus, "pending_review");
  assert.equal(result.taskId, "workflow-1");
  assert.equal(result.parameterChanges[0].before, 20);
  assert.equal(result.parameterChanges[0].after, 24);
  assert.equal(result.validation.status, "pass");
  assert.equal(result.validation.gates?.[0].gate, "geometry");
  assert.equal(result.risk.level, "medium");
  assert.equal(result.risk.reasons.some((reason) => reason.includes("最小壁厚不足")), true);
  assert.equal(result.files[0].kind, "added");
  assert.equal(result.files[0].evidence, "sha256");
  assert.equal(result.files[0].afterUrl?.includes("signature=real"), true);
  assert.equal(result.geometry.status, "unknown");
  assert.equal(result.code.status, "unknown");
  assert.equal(result.agentLogs.some((log) => log.includes("自动修复代码已生成")), true);
});


test("missing validation and risk evidence never become a success", () => {
  const detail = durableDetail();
  detail.validation_summary = {};
  detail.risk_summary = {};
  detail.candidate_artifacts = [];

  const result = adaptDurableChangeSet(detail, "panel-1");

  assert.equal(result.validation.status, "unknown");
  assert.equal(result.risk.level, "unknown");
  assert.deepEqual(result.files, []);
});
