import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.execution.backend import MaterializedExecutionOutcome
from tests.native_execution_adapter import CapabilityExecutionAdapter
from app.execution.compat_executor import (
    CompatibilityExecutor,
    _normalized_error_type,
)
from app.execution.contracts import (
    ArtifactInput,
    ExecutionError,
    ExecutionErrorCategory,
    ExecutionResult,
    ExecutionSource,
    ExecutionSpec,
    ExecutionStatus,
    OutputDeclaration,
    ResourceLimits,
    RuntimeRequirement,
)
from app.execution.podman_backend import (
    PodmanExecutionBackend,
    RuntimeSnapshot,
    inspect_container_runtime,
)
from app.sandbox.executor import SandboxResult


IMAGE_DIGEST = f"sha256:{'b' * 64}"


@pytest.mark.parametrize(
    ("status", "category", "runtime_type", "expected"),
    [
        (ExecutionStatus.FAILED, ExecutionErrorCategory.INFRASTRUCTURE, "SandboxUnavailable", "SandboxUnavailable"),
        (ExecutionStatus.FAILED, ExecutionErrorCategory.INFRASTRUCTURE, "DockerError", "ContainerLaunchError"),
        (ExecutionStatus.TIMED_OUT, ExecutionErrorCategory.TIMEOUT, "TimeoutError", "ExecutionTimeout"),
        (ExecutionStatus.OOM, ExecutionErrorCategory.RESOURCE, "MemoryError", "ExecutionOOM"),
        (ExecutionStatus.FAILED, ExecutionErrorCategory.USER_CODE, "SyntaxError", "InvalidCode"),
        (ExecutionStatus.FAILED, ExecutionErrorCategory.CAD_KERNEL, "StandardFailure", "CADKernelError"),
        (ExecutionStatus.ARTIFACT_REJECTED, ExecutionErrorCategory.ARTIFACT, None, "ArtifactRejected"),
        (ExecutionStatus.CANCELLED, ExecutionErrorCategory.CANCELLATION, None, "ExecutionCancelled"),
    ],
)
def test_compatibility_boundary_normalizes_execution_failures(
    status,
    category,
    runtime_type,
    expected,
):
    evidence = {"runtime_error_type": runtime_type} if runtime_type else {}
    result = ExecutionResult(
        execution_attempt_id="attempt-normalized-error",
        status=status,
        error=ExecutionError(
            category=category,
            code="normalized_test",
            message="failure",
            evidence=evidence,
        ),
    )

    assert _normalized_error_type(result) == expected


def _spec(code: str = "result = cq.Workplane('XY').box(1, 1, 1)", **updates):
    values = {
        "execution_attempt_id": "attempt-backend-01",
        "workflow_run_id": "workflow-backend-01",
        "step_run_id": "step-backend-01",
        "tenant_id": "tenant-backend-01",
        "project_id": "project-backend-01",
        "idempotency_key": "workflow-backend-01:model:1",
        "capability": "mcad.cadquery",
        "operation": "generate",
        "mode": "3d",
        "source": ExecutionSource(
            language="python",
            code=code,
            sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
        ),
        "outputs": (
            OutputDeclaration(name="step", media_type="model/step"),
            OutputDeclaration(name="stl", media_type="model/stl"),
        ),
        "runtime": RuntimeRequirement(
            image_digest=IMAGE_DIGEST,
            platform="linux/arm64",
        ),
        "limits": ResourceLimits(timeout_seconds=60),
    }
    values.update(updates)
    return ExecutionSpec(**values)


def _freecad_spec(params=None):
    task = {
        "schema_version": "mcad-capability-task.v1",
        "capability": "freecad",
        "operation": "execute",
        "params": params or {},
        "inputs": {},
    }
    code = json.dumps(task, sort_keys=True)
    return _spec(
        code,
        capability="mcad.freecad",
        operation="execute",
        source=ExecutionSource(
            language="json",
            code=code,
            sha256=hashlib.sha256(code.encode()).hexdigest(),
        ),
        outputs=(),
    )


class RecordingSandboxExecutor:
    def __init__(self, result: SandboxResult):
        self.result = result
        self.calls = []

    async def execute(
        self,
        code,
        mode="3d",
        extra_files=None,
        timeout_s=None,
        task=None,
        resource_limits=None,
    ):
        self.calls.append((code, mode, extra_files or {}, timeout_s, task))
        return self.result


def _runtime_snapshot(digest: str = IMAGE_DIGEST):
    return RuntimeSnapshot(
        image_digest=digest,
        platform="linux/arm64",
        versions={"python": "3.11.15", "cadquery": "2.8.0", "ocp": "7.9.3.1"},
    )


def _successful_sandbox(tmp_path: Path):
    work_dir = tmp_path / "work"
    output_dir = work_dir / "output"
    output_dir.mkdir(parents=True)
    step = output_dir / "result.step"
    stl = output_dir / "result.stl"
    step.write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;\n")
    stl.write_bytes(b"solid box\nendsolid box\n")
    return SandboxResult(
        success=True,
        files={"result.step": step, "result.stl": stl},
        error_type=None,
        error_message=None,
        traceback=None,
        execution_time_ms=17,
        work_dir=work_dir,
    )


@pytest.mark.asyncio
async def test_disabled_program_cannot_run_from_a_saved_plan(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, 'freecad_allow_programs', False)
    backend = PodmanExecutionBackend(image_ref='cad-agent-sandbox:test', runtime_inspector=lambda: _runtime_snapshot())
    spec = _freecad_spec({'plan': {'operations': [{'action': 'api.execute', 'args': {'source': 'pass'}}]}})
    outcome = await backend.execute(spec)
    assert outcome.result.error.code == 'freecad_program_disabled'


@pytest.mark.asyncio
async def test_compatibility_executor_normalizes_runtime_probe_failure(tmp_path):
    class UnavailableBackend:
        def runtime_snapshot(self):
            raise RuntimeError("podman socket secret-detail unavailable")

        async def execute(self, *_args, **_kwargs):
            pytest.fail("execution must not be submitted without a runtime snapshot")

    result = await CompatibilityExecutor(UnavailableBackend()).execute(
        "result = cq.Workplane('XY').box(1, 1, 1)"
    )

    assert result.success is False
    assert result.error_type == "SandboxUnavailable"
    assert "MCAD execution runtime is unavailable" in result.error_message
    assert result.work_dir.is_dir()


@pytest.mark.asyncio
async def test_backend_materializes_verified_outputs_and_provenance(tmp_path):
    sandbox = RecordingSandboxExecutor(_successful_sandbox(tmp_path))
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    outcome = await backend.execute(_spec())

    assert isinstance(outcome, MaterializedExecutionOutcome)
    assert outcome.result.status is ExecutionStatus.SUCCEEDED
    assert {item.name for item in outcome.result.outputs} == {"result.step", "result.stl"}
    assert set(outcome.files) == {"step", "stl"}
    assert outcome.result.provenance.image_digest == IMAGE_DIGEST
    assert outcome.result.provenance.code_hash == _spec().source.sha256
    assert sandbox.calls[0][0] == _spec().source.code


@pytest.mark.asyncio
async def test_backend_rejects_success_with_missing_required_artifact(tmp_path):
    result = _successful_sandbox(tmp_path)
    result.files.pop("result.step")
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=RecordingSandboxExecutor(result),
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    outcome = await backend.execute(_spec())

    assert outcome.result.status is ExecutionStatus.ARTIFACT_REJECTED
    assert outcome.result.error.code == "missing_required_output"
    assert outcome.files == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code,category", [
    ("object_not_found", ExecutionErrorCategory.USER_CODE),
    ("object_name_conflict", ExecutionErrorCategory.USER_CODE),
    ("object_type_mismatch", ExecutionErrorCategory.USER_CODE),
    ("sketch_conflicting_constraints", ExecutionErrorCategory.VALIDATION),
    ("shape_check_failed", ExecutionErrorCategory.CAD_KERNEL),
    ("invalid_document_object", ExecutionErrorCategory.CAD_KERNEL),
    ("freecad_internal_error", ExecutionErrorCategory.INTERNAL),
])
async def test_backend_preserves_structured_freecad_error(tmp_path, error_code, category):
    sandbox = RecordingSandboxExecutor(SandboxResult(
        success=False,
        files={},
        error_type="StructuredExecutionError",
        error_message="Sketch solver reported conflicting constraints",
        traceback="internal traceback must not be projected",
        execution_time_ms=9,
        work_dir=tmp_path,
        error_code=error_code,
        error_details={
            "schema_version": "mcad-error.v1",
            "code": error_code,
            "message": "Sketch solver reported conflicting constraints",
            "operation_id": "constraint-04",
            "action": "sketch.add_constraint",
            "details": {"object": "Sketch", "solver_status": -3},
        },
    ))
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    outcome = await backend.execute(_freecad_spec())

    assert outcome.result.error.code == error_code
    assert outcome.result.error.category is category
    assert outcome.result.error.operation_id == "constraint-04"
    assert outcome.result.error.action == "sketch.add_constraint"
    assert outcome.result.error.details["solver_status"] == -3
    assert outcome.result.error.retryable is False
    assert "traceback" not in outcome.result.error.model_dump(mode="json")


async def _freecad_unstructured_failure(tmp_path, error_type):
    sandbox = RecordingSandboxExecutor(SandboxResult(
        success=False,
        files={},
        error_type=error_type,
        error_message="unstructured failure",
        traceback=None,
        execution_time_ms=2,
        work_dir=tmp_path,
    ))
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    return await backend.execute(_freecad_spec())


@pytest.mark.asyncio
async def test_freecad_backend_timeout_is_preserved(tmp_path):
    outcome = await _freecad_unstructured_failure(tmp_path, "TimeoutError")
    assert outcome.result.status is ExecutionStatus.TIMED_OUT
    assert outcome.result.error.code == "execution_timeout"


@pytest.mark.asyncio
async def test_freecad_failure_without_structured_envelope_is_protocol_error(tmp_path):
    outcome = await _freecad_unstructured_failure(tmp_path, "RuntimeError")
    assert outcome.result.error.code == "sandbox_protocol_error"
    assert outcome.result.error.category is ExecutionErrorCategory.INFRASTRUCTURE


@pytest.mark.asyncio
async def test_backend_forwards_only_typed_json_capability_task(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    artifact = work / "inspect.json"
    artifact.write_text('{"solids":1}', encoding="utf-8")
    metadata = work / "capability-result.json"
    metadata.write_text('{"exit_code":0}', encoding="utf-8")
    sandbox = RecordingSandboxExecutor(
        SandboxResult(
            success=True,
            files={"artifact": artifact, "capability-result": metadata},
            error_type=None,
            error_message=None,
            traceback=None,
            execution_time_ms=4,
            work_dir=work,
        )
    )
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )
    task = {
        "schema_version": "mcad-capability-task.v1",
        "capability": "geometry",
        "operation": "validate",
        "params": {"artifacts": [{"role": "input", "format": "step"}], "output": "inspect.json"},
        "inputs": {"input": "input-part.step"},
    }
    source_code = json.dumps(task, sort_keys=True, separators=(",", ":"))
    spec = _spec(
        capability="mcad.geometry",
        operation="validate",
        mode="analysis",
        source=ExecutionSource(
            language="json",
            code=source_code,
            sha256=hashlib.sha256(source_code.encode()).hexdigest(),
        ),
        outputs=(
            OutputDeclaration(name="artifact", media_type="application/json"),
            OutputDeclaration(name="capability-result", media_type="application/json"),
        ),
    )

    outcome = await backend.execute(spec)

    assert outcome.result.status is ExecutionStatus.SUCCEEDED
    assert sandbox.calls[0][4] == task


@pytest.mark.asyncio
async def test_capability_adapter_forwards_revision_fence_and_typed_multi_outputs(
    tmp_path,
):
    class RecordingBackend:
        def __init__(self):
            self.spec = None

        def runtime_snapshot(self):
            return _runtime_snapshot()

        async def execute(self, spec, **_kwargs):
            self.spec = spec
            return MaterializedExecutionOutcome(
                result=ExecutionResult(
                    execution_attempt_id=spec.execution_attempt_id,
                    status=ExecutionStatus.SUCCEEDED,
                ),
                files={},
                work_dir=tmp_path,
            )

    backend = RecordingBackend()
    adapter = CapabilityExecutionAdapter(backend)

    await adapter.execute(
        capability="freecad",
        operation="execute",
        request_id="freecad-adapter",
        params={"plan": {"schema_version": "freecad-operation-plan.v1"}},
        inputs={},
        artifact_media_type="application/octet-stream",
        mode="3d",
        timeout_seconds=120,
        output_bytes=4 * 1024 * 1024,
        expected_base_revision_id="revision-base-1",
        declared_outputs={
            "fcstd": "application/vnd.freecad.fcstd",
            "state": "application/json",
            "step": "model/step",
        },
    )

    assert backend.spec.expected_base_revision_id == "revision-base-1"
    assert backend.spec.limits.output_bytes == ResourceLimits().output_bytes
    assert all(output.max_size_bytes == 4 * 1024 * 1024 for output in backend.spec.outputs
               if output.name != "capability-result")
    assert {output.name for output in backend.spec.outputs} == {
        "fcstd",
        "state",
        "step",
        "capability-result",
    }


@pytest.mark.asyncio
async def test_backend_rejects_traversal_in_materialized_input_filename(tmp_path):
    source = tmp_path / "part.step"
    source.write_bytes(b"STEP")
    declaration = ArtifactInput(
        artifact_id="input-traversal",
        filename="../part.step",
        sha256=hashlib.sha256(b"STEP").hexdigest(),
        size_bytes=4,
        media_type="model/step",
    )
    sandbox = RecordingSandboxExecutor(_successful_sandbox(tmp_path))
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    outcome = await backend.execute(
        _spec(inputs=(declaration,)),
        materialized_inputs={"input-traversal": source},
    )

    assert outcome.result.status is ExecutionStatus.ARTIFACT_REJECTED
    assert "filename" in outcome.result.error.message
    assert sandbox.calls == []


@pytest.mark.asyncio
async def test_backend_normalizes_runtime_unavailable_without_leaking_secrets(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sandbox = RecordingSandboxExecutor(
        SandboxResult(
            success=False,
            files={},
            error_type="SandboxUnavailable",
            error_message="socket failed; token=top-secret",
            traceback=None,
            execution_time_ms=1,
            work_dir=work_dir,
        )
    )
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    outcome = await backend.execute(_spec(), redacted_values=("top-secret",))
    serialized = outcome.result.model_dump_json()

    assert outcome.result.status is ExecutionStatus.FAILED
    assert outcome.result.error.category.value == "infrastructure"
    assert "top-secret" not in serialized
    assert "[REDACTED]" in serialized


@pytest.mark.asyncio
async def test_backend_rejects_runtime_digest_mismatch_before_execution(tmp_path):
    sandbox = RecordingSandboxExecutor(_successful_sandbox(tmp_path))
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=sandbox,
        runtime_inspector=lambda: _runtime_snapshot(f"sha256:{'c' * 64}"),
    )

    outcome = await backend.execute(_spec())

    assert outcome.result.status is ExecutionStatus.FAILED
    assert outcome.result.error.code == "runtime_digest_mismatch"
    assert sandbox.calls == []


@pytest.mark.asyncio
async def test_compatibility_executor_preserves_sandbox_result_shape(tmp_path):
    backend = PodmanExecutionBackend(
        image_ref="cad-agent-sandbox:test",
        sandbox_executor=RecordingSandboxExecutor(_successful_sandbox(tmp_path)),
        runtime_inspector=lambda: _runtime_snapshot(),
    )

    result = await CompatibilityExecutor(backend).execute(_spec().source.code)

    assert result.success is True
    assert set(result.files) == {"result.step", "result.stl"}
    assert result.error_type is None
    assert result.work_dir == tmp_path / "work"


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("RUN_REAL_PODMAN") != "1",
    reason="set RUN_REAL_PODMAN=1 to exercise the actual sandbox image",
)
async def test_real_podman_backend_exports_step_and_stl():
    from tests.native_runtime import native_backend

    backend = native_backend()
    snapshot = backend.runtime_snapshot()
    spec = _spec(
        runtime=RuntimeRequirement(
            image_digest=snapshot.image_digest,
            platform=snapshot.platform,
        ),
        limits=ResourceLimits.from_configured_memory(
            os.environ.get("SANDBOX_MEMORY_LIMIT", "512m"), timeout_seconds=60,
        ),
    )
    outcome = await backend.execute(spec)

    assert outcome.result.status is ExecutionStatus.SUCCEEDED
    assert set(outcome.files) == {"step", "stl"}
    assert all(path.exists() and path.stat().st_size > 0 for path in outcome.files.values())

def test_output_role_is_exact_or_unambiguous(tmp_path):
    primary, extra = (tmp_path / name for name in ("primary.step", "extra.step"))
    for part in (primary, extra):
        part.write_bytes(part.name.encode())
    spec = _spec(outputs=(OutputDeclaration(name="step", media_type="model/step"),))
    for items in ({"other": extra, "step": primary}, {"step": primary, "other": extra}):
        paths, _ = PodmanExecutionBackend._verified_outputs(spec, items)
        assert paths["step"] == primary
    with pytest.raises(ValueError, match="ambiguous"):
        PodmanExecutionBackend._verified_outputs(spec, {"first": primary, "second": extra})


def test_image_inspection_uses_configured_sandbox_timeout(monkeypatch, tmp_path):
    from app.config import settings

    monkeypatch.setattr(settings, "sandbox_timeout_s", 1)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "image").write_text("import time\ntime.sleep(2)\n")
    with pytest.raises(subprocess.TimeoutExpired) as error:
        inspect_container_runtime(sys.executable, IMAGE_DIGEST)
    assert error.value.timeout == 1
    assert error.value.cmd == [sys.executable, "image", "inspect", IMAGE_DIGEST]


def test_runtime_failure_is_coalesced_then_recovers(monkeypatch):
    import app.execution.podman_backend as runtime
    now, calls = [10.0], []
    def inspect():
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("engine temporarily unavailable")
        return _runtime_snapshot()
    monkeypatch.setattr(runtime, "monotonic", lambda: now[0])
    backend = PodmanExecutionBackend(image_ref="test", runtime_inspector=inspect)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            backend.runtime_snapshot()
    assert len(calls) == 1
    now[0] += runtime.settings.dependency_readiness_timeout_s + 1
    assert backend.runtime_snapshot() == _runtime_snapshot()
    assert len(calls) == 2
