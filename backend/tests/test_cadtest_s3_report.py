from __future__ import annotations


def test_s3_html_shows_receipt_evidence_and_separates_not_applicable():
    from benchmark.cad_test_report import render_html

    report = {
        "manifest": {"run_id": "s3-test", "dataset_hash": "dataset", "case_ids": ["case-1"]},
        "summary": {},
        "stage_summary": {
            "S3": {"passed": 1, "failed": 0, "undetermined": 0, "unavailable": 0,
                   "not_applicable": 1, "blocked": 0, "error": 0, "total": 2},
        },
        "cases": [{
            "id": "case-1", "difficulty": "basic", "path": "assembly",
            "description": "fit check",
            "runs": [{
                "case_id": "case-1", "repeat": 1, "passed": False,
                "stage_acceptance": {
                    "S3": {"stage": "S3", "status": "passed",
                           "reason": "required_assembly_checks_passed",
                           "checks": [{"id": "fit", "status": "pass"}]},
                },
            }],
        }],
    }

    rendered = render_html(report)

    assert "S3 assembly evidence" in rendered
    assert "required_assembly_checks_passed" in rendered
    assert "passed 1 / 1 applicable attempts (1 explicitly not applicable)" in rendered
