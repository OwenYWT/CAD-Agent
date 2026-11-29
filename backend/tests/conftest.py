"""Shared fixtures and pytest configuration for CAD Agent tests."""
import os

import pytest

os.environ.setdefault("APP_ENVIRONMENT", "test")

from app.config import settings


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "unit: pure unit tests, no external deps")
    config.addinivalue_line("markers", "docker: requires Docker daemon running")
    config.addinivalue_line("markers", "llm: requires ANTHROPIC_API_KEY")
    config.addinivalue_line("markers", "slow: tests that take >10s")
    config.addinivalue_line(
        "markers",
        "auth: exercises the login/auth system with auth_required ON",
    )


@pytest.fixture(autouse=True)
def _auth_off_by_default(request, monkeypatch):
    """The production default is auth_required=True (every API route needs a login
    token). The bulk of the suite predates auth and exercises non-auth features with
    `api_keys=[]` meaning "auth off". To keep that contract explicit, default every
    test to auth_required=False here. Tests that specifically verify auth behavior
    opt back in with the `auth` marker (or set auth_required True themselves)."""
    if request.node.get_closest_marker("auth"):
        return
    monkeypatch.setattr(settings, "auth_required", False, raising=False)


@pytest.fixture
def job_database_url():
    return os.environ["CAD_MODEL_JOB_TEST_DATABASE_URL"]


@pytest.fixture
def current_reference_evidence(tmp_path):
    """Simulate the approved contract format; this fixture is not a dataset approval."""
    import hashlib
    import json
    from benchmark.cad_test_engine.reference_contract import load_reference_contract
    from benchmark.cad_test_engine.semantic_review import SEMANTIC_REVIEW_VERSION

    def build(case_id="case", passed=True):
        case = tmp_path / "reference-fixtures" / case_id
        case.mkdir(parents=True, exist_ok=True)
        (case / "reference.step").write_bytes(b"unit-test reference binding, not real geometry")
        (case / "prompt.txt").write_text("A solid.")
        (case / "checks.json").write_text(json.dumps([{
            "cadtest_id": "solid", "requirement_id": "solid", "requirement_type": "topology",
        }]))
        hashes = {name: hashlib.sha256((case / name).read_bytes()).hexdigest()
                  for name in ("reference.step", "prompt.txt", "checks.json")}
        (case / "case.json").write_text(json.dumps({
            "id": case_id, "linear_scale_mm_per_source_unit": 1,
            "file_hashes": {f"data/cases/{case_id}/{name}": digest for name, digest in hashes.items()},
            "semantic_review": {
                "schema_version": SEMANTIC_REVIEW_VERSION, "status": "approved",
                "case_id": case_id, "linear_scale_mm_per_source_unit": 1,
                "review_id": "unit-fixture", "reviewer": "independent-fixture-reviewer",
                "mode": "invariant_checks", "required_check_ids": ["solid"],
                "reviewed_requirement_ids": ["solid"],
                "reference_sha256": hashes["reference.step"], "prompt_sha256": hashes["prompt.txt"],
                "checks_sha256": hashes["checks.json"],
            },
        }))
        status = "pass" if passed else "fail"
        return {"case": {"id": case_id, "scorer_image": "sha256:" + "b" * 64}, "checks": [{
            "id": "semantic_invariant_review", "role": "required", "status": status,
            "expected": load_reference_contract(case),
            "observed": {"required_checks": [{"id": "solid", "status": status}]},
        }]}

    return build
