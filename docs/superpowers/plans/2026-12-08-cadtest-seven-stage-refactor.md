# CADTest Seven-Stage Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `execute-plan` phase-by-phase. Execute inline only; subagents are prohibited by the user.

**Goal:** Connect S1 and S2 acceptance to evidence from the same CADTest live attempt while preserving the existing generation, scoring, delivery, report compatibility, and CLI outcome.

**Architecture:** Keep `benchmark.cad_test_batch live` as the only normal acceptance path. Build stage outcomes from the existing per-attempt live snapshot, validated dataset case contract, and authoritative CADTest score; do not issue another planner request or rescore artifacts. Remove the temporary report-only placeholder integration, retain legacy reports as diagnostic input, and leave S3–S7 explicitly unimplemented.

**Tech Stack:** Python 3.11, pytest, existing CADTest dataset/reference contracts, live evaluation snapshots, JSON/HTML report renderer.

---

## Scope and File Map

- Modify `backend/benchmark/live.py` only to expose complete per-attempt provenance already present in the live evaluation report; do not add workflow activity calls.
- Modify `backend/benchmark/cad_test_batch.py` to evaluate stage outcomes from each completed row and validated dataset metadata, while leaving `results.jsonl`, metric aggregation, and return-code logic unchanged.
- Reuse or narrow `backend/cadtest/requirements.py` for S1 predicate evaluation and `backend/cadtest/modeling.py` for S2 evidence interpretation; avoid a second copy of scoring/reference policy.
- Modify `backend/benchmark/cad_test_engine/dataset.py` only if an explicit, hash-bound per-case stage contract must be loaded/validated from the existing case metadata. Do not infer normative checks from model output.
- Modify `backend/benchmark/cad_test_report.py` to render actual S1/S2 results, distinguish unavailable/blocked/undetermined/not-implemented, and preserve rendering of old reports.
- Modify `backend/tests/test_cadtest_live_batch_closure.py`, `backend/tests/test_cadtest_s1.py`, `backend/tests/test_cadtest_s2.py`, and `backend/tests/test_cad_test_report_html.py` with behavior-focused regression tests.
- Update `backend/benchmark/README.md`, `backend/benchmark/S1.md`, and `backend/benchmark/S2.md` to present the existing live command as the normal acceptance command; keep standalone probe/replay instructions explicitly diagnostic.
- Remove temporary `backend/benchmark/cad_test_stages.py` and its test/report wiring after replacement behavior is covered by failing-first tests.

## Phase 1: Characterize Same-Run Evidence

### Task 1: Lock report and execution invariants

**Files:**
- Test: `backend/tests/test_cadtest_live_batch_closure.py`

- [ ] Add a live batch test with one row containing `source`, `live_evaluation.evidence`, `live_evaluation.timeline`, `cad_test`, and `artifact_gate`; assert stage evaluation receives the same workflow/case/dataset/artifact identity.
- [ ] In that test, make `run_live_case` an `AsyncMock` and scoring results fixed in the row; assert it is awaited exactly once and no scorer/planner entry point is called by report annotation.
- [ ] Assert `results.jsonl` remains byte-for-byte equal to the unannotated execution rows; assert the pre-existing `summary`, row `passed`, and live exit code are unchanged by stage fields.
- [ ] Add controls for a trusted CADTest failed verdict, missing score, and worker-unavailable row; require different stage states (`failed`, `undetermined`/`unavailable`, `unavailable`) without changing the original batch result.
- [ ] Run `python -X utf8 -m pytest tests/test_cadtest_live_batch_closure.py -q` from `backend`; confirm the new assertions fail against the report-only placeholder implementation.

### Task 2: Characterize dataset stage-contract availability

**Files:**
- Test: `backend/tests/test_cadtest_s1.py`
- Test: `backend/tests/test_cadtest_s2.py`
- Test: `backend/tests/test_cad_test_self_contained.py`

- [ ] Extend the temporary validated-dataset fixture in `backend/tests/test_cad_test_self_contained.py` to distinguish a human-bound S1 contract from absent or mismatched contract metadata.
- [ ] Assert contract identity binds case ID, exact prompt digest, checks digest, unit scale, and dataset hash; contract absence yields `undetermined`, never a guessed pass.
- [ ] Assert `test_only` semantic review cannot produce a formal S2 verdict and a formally reviewed contract must match the same dataset case used by the score.
- [ ] Run the three targeted test modules and confirm failures are due to the missing live contract path, not fixture or import errors.

## Phase 2: Connect S1/S2 to the Existing Live Attempt

### Task 3: Evaluate S1 from the actual requirements activity

**Files:**
- Modify: `backend/cadtest/requirements.py`
- Modify: `backend/benchmark/live.py`
- Modify: `backend/benchmark/cad_test_batch.py`
- Test: `backend/tests/test_cadtest_s1.py`
- Test: `backend/tests/test_cadtest_live_batch_closure.py`

- [ ] Define one pure S1 function that accepts the independently validated per-case S1 contract plus the actual `live_evaluation` snapshot from `benchmark_row_from_live_report`; it must reject missing, conflicting, failed, unlinked, wrong-workflow, wrong-prompt, and wrong-dataset evidence.
- [ ] Bind S1 checks to independently authored case requirements; reuse existing hash-bound semantic review/check metadata only where it explicitly defines the requirement being assessed. Do not claim external knowledge lookup when no source provenance exists.
- [ ] Route worker/workflow failures to `unavailable` or `blocked` before invoking requirement predicates; route a trusted predicate mismatch to `failed`; route missing/ambiguous contract/evidence to `undetermined`.
- [ ] Add S1 result to the in-memory row after `run_live_case` and before final report serialization; write no stage-specific keys into `results.jsonl` unless its existing schema is explicitly versioned (default is preserve it unchanged).
- [ ] Run `python -X utf8 -m pytest tests/test_cadtest_s1.py tests/test_cadtest_live_batch_closure.py -q`; require all S1 controls and legacy report assertions pass.

### Task 4: Derive S2 from the authoritative CADTest receipt

**Files:**
- Modify: `backend/cadtest/modeling.py`
- Modify: `backend/app/evaluation/cad_test_evidence.py` only if a stable authoritative projection is missing
- Modify: `backend/benchmark/cad_test_batch.py`
- Test: `backend/tests/test_cadtest_s2.py`
- Test: `backend/tests/test_cadtest_live_batch_closure.py`

- [ ] Replace any S2 validation that duplicates scorer/reference/semantic-review policy with a projection over the already normalized `cad_test` receipt; use the scorer's validated identity and required check outcomes as the authority.
- [ ] Bind S2 to the current row's case, dataset hash, workflow ID, artifact digest, evaluator/worker build identity, and per-case reference contract identity; any mismatch must be `undetermined`.
- [ ] Map a trustworthy required geometry check pass to `passed`, a trustworthy required geometry check failure to `failed`, a blocked score to `blocked`, a runtime/worker failure to `unavailable`, and absent/inconsistent identity/evidence to `undetermined`.
- [ ] Apply native-delivery requirements only when the validated case contract requires them; 2D cases must not inherit 3D FCStd requirements.
- [ ] Test that the candidate artifact is scored once, report projection does not invoke `run_cad_test` or `run_cad_test_bundle`, and a score for another case/artifact cannot satisfy S2.
- [ ] Run `python -X utf8 -m pytest tests/test_cadtest_s2.py tests/test_cadtest_live_batch_closure.py -q`.

### Task 5: Remove detached placeholder execution from normal acceptance

**Files:**
- Modify: `backend/benchmark/cad_test_batch.py`
- Modify: `backend/benchmark/cad_test_report.py`
- Delete: `backend/benchmark/cad_test_stages.py`
- Modify: `backend/tests/test_cadtest_live_batch_closure.py`
- Modify: `backend/tests/test_cad_test_report_html.py`

- [ ] Remove the temporary `annotate_batch_report` call and its module; replace it with the S1/S2 evaluators called per run using the live row and validated dataset contract.
- [ ] Keep all seven stage keys in the report schema, but populate S1/S2 from evaluators and S3–S7 with `not_implemented`; never populate all seven as generic `undetermined`.
- [ ] Render each stage's status, reason, and evidence references. Derive HTML summaries from the actual per-run stage records, including all attempts in each denominator.
- [ ] Render old reports with no `stage_acceptance` without changing legacy data or making them appear stage-passed.
- [ ] Run `python -X utf8 -m pytest tests/test_cadtest_live_batch_closure.py tests/test_cad_test_report_html.py -q`.

## Phase 3: Compatibility, Documentation, and Closure

### Task 6: Preserve batch behavior and legacy report semantics

**Files:**
- Test: `backend/tests/test_cadtest_live_batch_closure.py`
- Test: `backend/tests/test_cadtest_s1.py`
- Test: `backend/tests/test_cadtest_s2.py`
- Test: `backend/tests/test_cad_test_report_html.py`

- [ ] Assert row model verdict, `passed`, aggregate summary, `results.jsonl`, and live CLI return code match the pre-stage behavior for pass, model fail, unavailable, and blocked examples.
- [ ] Assert every selected attempt appears in each implemented stage denominator and unselected cases are absent.
- [ ] Assert legacy report source bytes are unchanged by replay/render; no old `passed` value upgrades S1 or S2.
- [ ] Run `python -X utf8 -m pytest tests/test_cadtest_s1.py tests/test_cadtest_s2.py tests/test_cadtest_live_batch_closure.py tests/test_cad_test_report_html.py tests/test_cad_test_external_recheck.py -q`.

### Task 7: Update user documentation and verify integration

**Files:**
- Modify: `backend/benchmark/README.md`
- Modify: `backend/benchmark/S1.md`
- Modify: `backend/benchmark/S2.md`
- Test: same focused modules from Task 6

- [ ] Document `python -X utf8 -m benchmark.cad_test_batch live ...` as the sole normal acceptance flow; explicitly say stage checking neither regenerates nor rescores.
- [ ] Mark `cad_test_s1 live` as a diagnostic probe and both replay commands as historical diagnosis only.
- [ ] Document that a run with no active Worker poller is an infrastructure closure failure, not an S1/S2 model verdict.
- [ ] Run focused tests from Task 6, `git diff --check`, and inspect `git diff --stat` plus the exact changed-file list.
- [ ] Do not commit, amend, push, or stage unrelated QA artifacts unless the user separately requests it.

## Completion Gate

- The existing live command creates one candidate and one authoritative CADTest score per attempt.
- S1 and S2 are computed from that same attempt and bound to its actual identities.
- The report distinguishes model failure from unavailable/blocked/incomplete evaluation.
- Existing batch metrics, `results.jsonl`, final delivery behavior, and default exit code are unchanged.
- S3–S7 visibly say `not_implemented`; no report-only fake stage pass exists.
- Focused tests and whitespace checks pass. Live validation is reported as blocked rather than passed if the Worker has no active poller.
