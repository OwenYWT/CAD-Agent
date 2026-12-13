"""Pure gate policy shared by workflow, candidate sealing and review.

Repair happens before this decision. Advisory uncertainty may be reviewed with
a note; a measured visual mismatch must never become an applicable candidate.
The legacy workflow switch only preserves pre-patch Temporal command histories.
"""
from typing import Literal


def geometry_preview_allowed(report: dict) -> bool:
    """Only a valid solid with complete, inconclusive acceptance evidence can be previewed."""
    contract = report.get('acceptance_contract') or {}
    artifacts = report.get('artifacts') or ()
    rows = (report.get('acceptance') or {}).get('evidence') or ()
    checks = contract.get('checks') or ()
    if (report.get('outcome') != 'indeterminate' or report.get('artifact_kind') != 'solid'
            or contract.get('schema_version') != 'engineering-acceptance.v2' or contract.get('unresolved')
            or not report.get('request_sha256') or not checks or len(rows) != len(checks)
            or sum(a['format'] == 'step' for a in artifacts) != 1
            or not all(a['parseable'] and a['valid'] and not a.get('issues') for a in artifacts)):
        return False
    # A failed measurement job or untrusted scope/inventory is not a
    # geometric observation. Keep the existing integrity gates for those.
    results = {r['check_id']: r['outcome'] for r in rows
               if r.get('details', {}).get('measurement_binding') and not r['details'].get('error_code')
               and not any(issue.startswith('measurement_error:') for issue in r.get('issues', ()))}
    if set(results) != {c['check_id'] for c in checks}:
        return False
    required = [results[c['check_id']] for c in checks if c.get('required', True)]
    return ('failed' not in required and
            bool('indeterminate' in required or contract.get('verification_limits')))


def gate_blocks(gate: str, mode: str, outcome: str | None, *,
                stage: Literal["workflow", "seal", "review"] = "review",
                legacy_visual_workflow: bool = False) -> bool:
    if gate not in {"geometry", "visual", "dfm", "bom"}:
        raise ValueError(f"unsupported gate: {gate}")
    if mode not in {"required", "advisory", "disabled"}:
        raise ValueError(f"unsupported gate mode: {mode}")
    if outcome not in {None, "passed", "failed", "indeterminate"}:
        raise ValueError(f"unsupported gate outcome: {outcome}")
    if stage not in {"workflow", "seal", "review"}:
        raise ValueError(f"unsupported gate stage: {stage}")
    if mode == "disabled":
        return outcome is not None
    # An enabled gate must supply evidence, including advisory uncertainty.
    if outcome is None:
        return True
    return (mode == "required" and outcome != "passed") or (
        gate == "visual" and outcome == "failed"
        and not (stage == "workflow" and legacy_visual_workflow)
    )
