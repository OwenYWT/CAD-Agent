import hashlib
import json

import pytest

from benchmark.cad_test_engine.semantic_review import load_semantic_review


def _case(tmp_path, review=None):
    case = tmp_path / "case"
    case.mkdir()
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"Build a centered prism.",
        "checks.json": b"[]",
    }
    for name, data in contents.items():
        (case / name).write_bytes(data)
    metadata = {
        "id": "case-1",
        "linear_scale_mm_per_source_unit": 1,
        "file_hashes": {
            f"data/cases/case-1/{name}": hashlib.sha256(data).hexdigest()
            for name, data in contents.items()
        },
    }
    if review is not None:
        metadata["semantic_review"] = review
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    return case, contents, metadata


def _approved_review(contents):
    return {
        "schema_version": "cad-test-semantic-review.v2",
        "case_id": "case-1", "linear_scale_mm_per_source_unit": 1,
        "status": "approved",
        "review_id": "review-001",
        "reviewer": "independent-reviewer",
        "mode": "fixed_reference",
        "reference_sha256": hashlib.sha256(contents["reference.step"]).hexdigest(),
        "prompt_sha256": hashlib.sha256(contents["prompt.txt"]).hexdigest(),
        "checks_sha256": hashlib.sha256(contents["checks.json"]).hexdigest(),
    }


def test_missing_semantic_review_is_explicitly_unreviewed(tmp_path):
    case, _, _ = _case(tmp_path)

    review = load_semantic_review(case)

    assert review["status"] == "unreviewed"
    assert review["reason"] == "semantic_review_missing"


def test_semantic_review_binds_prompt_reference_and_check_files(tmp_path):
    case, contents, metadata = _case(tmp_path)
    review = _approved_review(contents)
    review["reference_sha256"] = "0" * 64
    metadata["semantic_review"] = review
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")

    review = load_semantic_review(case)

    assert review["status"] == "blocked"
    assert review["reason"] == "semantic_review_binding_mismatch"


def test_valid_review_requires_an_explicit_supported_mode(tmp_path):
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"Build a centered prism.",
        "checks.json": b"[]",
    }
    case, _, _ = _case(tmp_path, _approved_review(contents))

    review = load_semantic_review(case)

    assert review["status"] == "approved"
    assert review["mode"] == "fixed_reference"
    assert review["review_id"] == "review-001"


def test_test_only_review_is_blocked_even_when_all_bindings_are_valid(tmp_path):
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"Build a centered prism.",
        "checks.json": b"[]",
    }
    review = _approved_review(contents)
    review["test_only"] = True
    case, _, _ = _case(tmp_path, review)

    loaded = load_semantic_review(case)

    assert loaded["status"] == "blocked"
    assert loaded["reason"] == "semantic_review_test_only"


@pytest.mark.parametrize("flag", ["false", "true", None, 0, 1, [], {}],
                         ids=["string-false", "string-true", "null", "zero", "one", "list", "object"])
def test_test_only_flag_must_be_boolean_false_when_present(tmp_path, flag):
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"Build a centered prism.",
        "checks.json": b"[]",
    }
    review = _approved_review(contents)
    review["test_only"] = flag
    case, _, _ = _case(tmp_path, review)

    loaded = load_semantic_review(case)

    assert loaded["status"] == "blocked"
    assert loaded["reason"] == "semantic_review_test_only"


@pytest.mark.parametrize("field,declaration", [
    ("reviewer", "TEST ONLY - GENERATED; NOT HUMAN REVIEWED"),
    ("reviewer", "synthetic-test-only"),
    ("review_note", "Synthetic pipeline test only; not a semantic audit or benchmark result."),
    ("source", "test-only"),
    ("provenance", "NOT HUMAN-REVIEWED"),
], ids=["generated-reviewer", "synthetic-reviewer", "review-note", "source", "provenance"])
def test_synthetic_reviewer_declaration_is_not_an_approval(tmp_path, field, declaration):
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"Build a centered prism.",
        "checks.json": b"[]",
    }
    review = _approved_review(contents)
    review[field] = declaration
    case, _, _ = _case(tmp_path, review)

    loaded = load_semantic_review(case)

    assert loaded["status"] == "blocked"
    assert loaded["reason"] == "semantic_review_test_only"


def test_explicit_false_test_only_flag_preserves_valid_approval(tmp_path):
    case, contents, metadata = _case(tmp_path)
    metadata["semantic_review"] = {**_approved_review(contents), "test_only": False}
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")

    assert load_semantic_review(case)["status"] == "approved"


def test_negated_synthetic_description_does_not_trigger_test_only_block(tmp_path):
    case, contents, metadata = _case(tmp_path)
    review = _approved_review(contents)
    review["review_note"] = "The reference is not synthetic and was independently checked."
    metadata["semantic_review"] = review
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")

    assert load_semantic_review(case)["status"] == "approved"


def test_invariant_review_rejects_unmapped_prompt_requirements(tmp_path):
    contents = {
        "reference.step": b"reference",
        "prompt.txt": b"A centered prism with an opening.",
        "checks.json": json.dumps([{"cadtest_id": 1, "requirement_id": "positive_solid"}]).encode(),
    }
    review = _approved_review(contents)
    review.update(mode="invariant_checks", required_check_ids=[1],
                  reviewed_requirement_ids=["positive_solid", "centered_opening"])
    case, _, metadata = _case(tmp_path, review)
    (case / "checks.json").write_bytes(contents["checks.json"])
    for name in ("reference.step", "prompt.txt", "checks.json"):
        digest = hashlib.sha256((case / name).read_bytes()).hexdigest()
        metadata["file_hashes"][f"data/cases/case-1/{name}"] = digest
        metadata["semantic_review"][{
            "reference.step": "reference_sha256", "prompt.txt": "prompt_sha256",
            "checks.json": "checks_sha256",
        }[name]] = digest
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")

    assert load_semantic_review(case)["reason"] == "semantic_review_requirement_uncovered"
