# S2 Execution Report: Modeling and Geometry Acceptance

> Historical record of the initial S2 diagnostic replay implementation. Normal acceptance now
> uses the existing `cad_test_batch live` command and consumes the same attempt's official receipt.
> See [the consolidation record](../../superpowers/plans/2026-12-08-cadtest-s1-s2-consolidation.md)
> for the current scope and verification limits. The contract and replay commands below are diagnostic.

Date: 2026-12-08

S2 is delivered as a runnable staged acceptance slice. It reuses the existing STEP/DXF scorers and native delivery evidence without changing their geometry semantics.

## Delivered

- `backend/cadtest/modeling.py` provides a pure standard-library validator for `cadtest-s2-contract.v1`.
- The validator binds case, dataset, modeling route, reference contract, candidate/scorer artifact hashes, workflow/evaluator/worker identity, required geometry checks, semantic review, native delivery, and optional parametric editability evidence.
- Trusted geometry failure becomes `failed`; missing or contradictory evaluation evidence becomes `undetermined`; trusted geometry and delivery success becomes `passed`.
- `test_only` or synthetic semantic review records cannot produce a formal S2 verdict.
- `backend/benchmark/cad_test_s2.py replay` creates a new JSON/HTML diagnostic report and never overwrites the input report.
- Existing run fields and historical `passed` values remain unchanged. Every run remains in the S2 denominator. Legacy reports without S1 evidence receive an explicit S1 `undetermined` placeholder.
- Existing report HTML now displays an S2 stage summary while preserving the S1 view and legacy metrics.

## Verification

| Check | Result |
| --- | --- |
| S2 focused tests | 27 passed |
| S1/S2/report/STEP/DXF/runner regression set | 148 passed, 1 existing Pydantic warning |
| Architecture boundaries | Passed |
| `git diff --check` | Passed |
| CI required-test identity consumption | 27 executed, 26 listed S2 identities all present |
| Historical 100-case report replay | 0 passed, 0 failed, 300 undetermined; legacy `passed=true` preserved |

The historical replay is intentionally inconclusive because the report uses test-only or missing formal semantic approval and does not provide the current S2 contract identity for every run. This proves compatibility and prevents an old score from being upgraded by the new stage.

## User verification

Create a contract with the exact dataset and reference contract SHA-256 values, then run:

```powershell
Set-Location D:\project\projectcad\CAD-Agent\backend
python -X utf8 -m benchmark.cad_test_s2 replay `
  --contract path\to\cadtest-s2-contract.json `
  --input path\to\report.json `
  --out benchmark\reports\s2\manual-replay
```

Open `benchmark\reports\s2\manual-replay\report.html` and inspect `stage_acceptance.S2` in the JSON. S2 remains diagnostic and is not release eligible; S3 is not started by this delivery.
