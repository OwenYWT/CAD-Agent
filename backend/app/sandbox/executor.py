import asyncio
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import docker

from app.config import settings


def _is_timeout_exception(error: BaseException) -> bool:
    """Docker's streaming wait wraps urllib3 read deadlines in ConnectionError."""
    from requests.exceptions import Timeout
    from urllib3.exceptions import ReadTimeoutError

    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (Timeout, ReadTimeoutError, subprocess.TimeoutExpired)):
            return True
        pending.extend(
            child for child in (current.__cause__, current.__context__, *current.args)
            if isinstance(child, BaseException)
        )
    return False


@dataclass
class SandboxResult:
    success: bool
    files: dict[str, Path]
    error_type: str | None
    error_message: str | None
    traceback: str | None
    execution_time_ms: int
    work_dir: Path
    error_code: str | None = None
    error_details: dict = field(default_factory=dict)


class PodmanRuntime:
    def __init__(self, image_ref: str, sandbox_command: str | None = None):
        configured = (sandbox_command or settings.sandbox_command or "").strip()
        # SANDBOX_RUNTIME is authoritative. A stale template value such as
        # SANDBOX_COMMAND=docker must not make the Podman adapter invoke Docker.
        self.command = "podman" if configured in {"", "docker", "podman"} else configured
        self.image_ref = image_ref
        self._active: dict[int, tuple[str, subprocess.Popen]] = {}
        self._active_lock = threading.Lock()
        self._ensure_image_exists()

    def _ensure_image_exists(self):
        result = subprocess.run(
            [self.command, "image", "exists", self.image_ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Sandbox image '{self.image_ref}' not found for Podman. "
                "Run: podman build -f backend/sandbox/Dockerfile "
                "-t cad-agent-sandbox:dev ."
            )

    def run(
        self,
        input_dir: Path,
        output_dir: Path,
        timeout_s: int | None,
        resource_limits=None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, str, str]:
        if resource_limits is None:
            memory = settings.sandbox_memory_limit
            cpus = "1"
            pids = "128"
            tmpfs_size = "64m"
            output_bytes = 64 * 1024 * 1024
        else:
            memory = str(resource_limits.memory_bytes)
            cpus = f"{resource_limits.cpu_millis / 1000:g}"
            pids = str(resource_limits.pids)
            tmpfs_bytes = min(
                768 * 1024 * 1024,
                max(64 * 1024 * 1024, resource_limits.memory_bytes // 2),
            )
            tmpfs_size = f"{tmpfs_bytes // (1024 * 1024)}m"
            output_bytes = resource_limits.output_bytes
        container_name = f"cad-agent-{uuid.uuid4().hex}"
        if cancel_event is not None and cancel_event.is_set():
            return 130, "", "cancelled"
        cmd = [
            self.command, "run", "--rm",
            "--name", container_name,
            "--network", "none",
            *(["--env", "FREECAD_ALLOW_PROGRAMS=0"] if not settings.freecad_allow_programs else []),
            "--memory", memory,
            "--cpus", cpus,
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
            "--pids-limit", pids,
            "--ulimit", "nofile=256:512",
            "--ulimit", f"fsize={output_bytes}:{output_bytes}",
            "--read-only",
            "--tmpfs", f"/tmp:rw,size={tmpfs_size},noexec,nosuid",
            "-v", f"{input_dir.as_posix()}:/sandbox/input:ro",
            "-v", f"{output_dir.as_posix()}:/sandbox/output:rw",
            self.image_ref,
        ]
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if cancel_event is not None:
            with self._active_lock:
                self._active[id(cancel_event)] = (container_name, process)
        try:
            stdout, stderr = process.communicate(timeout=timeout_s)
            return process.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            self._force_remove(container_name)
            raise
        finally:
            if cancel_event is not None:
                with self._active_lock:
                    self._active.pop(id(cancel_event), None)

    def _force_remove(self, container_name: str) -> None:
        try:
            subprocess.run(
                [self.command, "rm", "-f", container_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
        except Exception:
            # The container may already have exited and --rm may already have
            # removed it.  The original execution result remains authoritative.
            pass

    def cancel(self, cancel_event: threading.Event) -> None:
        """Stop the one physical container associated with this execution."""
        cancel_event.set()
        active = None
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with self._active_lock:
                active = self._active.get(id(cancel_event))
            if active is not None:
                break
            time.sleep(0.01)
        if active is not None:
            container_name, process = active
            process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            self._force_remove(container_name)


class CadQueryExecutor:
    def __init__(
        self,
        runtime_name: str | None = None,
        image_ref: str | None = None,
        sandbox_command: str | None = None,
    ):
        self._client = None
        self._active_containers = {}
        self._active_lock = threading.Lock()
        self._semaphore: asyncio.Semaphore | None = None
        self._runtime_name = (runtime_name or settings.sandbox_runtime).strip().lower()
        self.image_ref = image_ref or settings.sandbox_image
        self.sandbox_command = sandbox_command

    @property
    def runtime(self) -> str:
        return self._runtime_name

    @property
    def client(self):
        if self._client is None:
            if self.runtime == "podman":
                self._client = PodmanRuntime(self.image_ref, self.sandbox_command)
            elif self.runtime == "docker":
                self._client = docker.from_env()
                try:
                    self._client.images.get(self.image_ref)
                except docker.errors.ImageNotFound:
                    raise RuntimeError(
                        f"Sandbox image '{self.image_ref}' not found. "
                        "Run: docker build -f backend/sandbox/Dockerfile "
                        "-t cad-agent-sandbox:dev ."
                    )
            else:
                raise RuntimeError(
                    f"Unsupported SANDBOX_RUNTIME '{settings.sandbox_runtime}'. Use 'docker' or 'podman'."
                )
        return self._client

    def _get_semaphore(self) -> asyncio.Semaphore:
        # Lazily created on the running loop. Caps simultaneous container spawns so
        # N concurrent testers can't exhaust host CPU/RAM (each container = 1 CPU + 512MB).
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(settings.sandbox_max_concurrent)
        return self._semaphore

    async def execute(
        self,
        code: str,
        mode: str = "3d",
        extra_files: dict[str, Path] | None = None,
        timeout_s: int | None = None,
        task: dict | None = None,
        resource_limits=None,
    ) -> SandboxResult:
        async with self._get_semaphore():
            loop = asyncio.get_event_loop()
            cancel_event = threading.Event() if self.runtime == "podman" or resource_limits is not None else None
            if (
                cancel_event is None
                and timeout_s is None
                and task is None
                and resource_limits is None
            ):
                execution = loop.run_in_executor(
                    None,
                    self._execute_sync,
                    code,
                    mode,
                    extra_files,
                )
            else:
                execution = loop.run_in_executor(
                    None,
                    self._execute_sync,
                    code,
                    mode,
                    extra_files,
                    timeout_s,
                    task,
                    resource_limits,
                    cancel_event,
                )
            if cancel_event is None:
                return await execution
            try:
                # Shield keeps the thread future alive long enough for us to stop
                # the physical container and wait for the Podman CLI to return.
                return await asyncio.shield(execution)
            except asyncio.CancelledError:
                # Cancellation leaves no caller to dispose of the sandbox input copy.
                # The thread may finish after a second cancellation interrupts cleanup.
                def discard_result(future):
                    if not future.cancelled() and future.exception() is None:
                        import shutil
                        directory = getattr(future.result(), "work_dir", None)
                        if directory is not None:
                            shutil.rmtree(directory, ignore_errors=True)

                execution.add_done_callback(discard_result)
                cancellation = loop.run_in_executor(
                    None,
                    self._cancel_execution,
                    cancel_event,
                )
                try:
                    await asyncio.shield(cancellation)
                except asyncio.CancelledError:
                    pass
                try:
                    await asyncio.shield(execution)
                except (asyncio.CancelledError, Exception):
                    pass
                raise

    def _cancel_execution(self, cancel_event):
        if self.runtime == "podman":
            self.client.cancel(cancel_event)
            return
        cancel_event.set()
        with self._active_lock:
            container = self._active_containers.get(id(cancel_event))
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass

    def _execute_sync(
        self,
        code: str,
        mode: str = "3d",
        extra_files: dict[str, Path] | None = None,
        timeout_s: int | None = None,
        task: dict | None = None,
        resource_limits=None,
        cancel_event: threading.Event | None = None,
    ) -> SandboxResult:
        effective_timeout = (None if resource_limits is not None and resource_limits.timeout_seconds is None
                             else timeout_s or settings.sandbox_timeout_s)
        work_dir = Path(tempfile.mkdtemp(prefix="cad_"))
        input_dir = work_dir / "input"
        output_dir = work_dir / "output"
        input_dir.mkdir()
        output_dir.mkdir()
        # The worker image runs as the fixed non-root UID 1000. Host UID mapping
        # differs between rootless Podman and Docker, so both runtimes need an
        # explicitly writable bind mount. The parent work directory remains
        # private to this execution.
        output_dir.chmod(0o777)

        # Write input code and execution mode
        (input_dir / "input.py").write_text(code,encoding="utf-8")
        (input_dir / "mode.txt").write_text(mode,encoding="utf-8")
        if task is not None:
            (input_dir / "task.json").write_text(
                json.dumps(task, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )

        # Copy extra files into the sandbox input directory
        if extra_files:
            import shutil
            for name, src_path in extra_files.items():
                if (
                    Path(name).name != name
                    or name.startswith(("-", "."))
                    or "/" in name
                    or "\\" in name
                ):
                    raise ValueError(f"unsafe sandbox input filename: {name}")
                if src_path.exists():
                    shutil.copy2(str(src_path), str(input_dir / name))

        # Private artifacts are commonly 0600 and owned by the host worker.
        # Normalize only these staged copies for the sandbox UID; originals
        # and the private parent retain their permissions. The mount is read-only.
        for staged_file in input_dir.iterdir():
            staged_file.chmod(0o444)
        input_dir.chmod(0o755)

        container = None
        start_time = time.time()

        # Acquire the Docker client + spawn the container, returning a clean
        # SandboxResult on any infrastructure failure (daemon down, image missing,
        # API error) instead of bubbling an unhandled exception up the pipeline.
        try:
            client = self.client
        except Exception as e:
            return SandboxResult(
                success=False, files={},
                error_type="SandboxUnavailable",
                error_message=f"沙箱不可用: {e}",
                traceback=None,
                execution_time_ms=0, work_dir=work_dir,
            )

        if self.runtime == "podman":
            try:
                returncode, stdout, stderr = client.run(
                    input_dir,
                    output_dir,
                    effective_timeout,
                    resource_limits,
                    cancel_event,
                )
            except subprocess.TimeoutExpired:
                elapsed = int((time.time() - start_time) * 1000)
                return SandboxResult(
                    success=False, files={},
                    error_type="TimeoutError",
                    error_message=f"Execution timed out after {effective_timeout}s",
                    traceback=None, execution_time_ms=elapsed, work_dir=work_dir,
                )
            if returncode != 0 and not (output_dir / "result.json").exists():
                elapsed = int((time.time() - start_time) * 1000)
                if returncode == 137:
                    return SandboxResult(
                        success=False,
                        files={},
                        error_type="OOMError",
                        error_message="Execution exceeded the sandbox memory limit",
                        traceback=None,
                        execution_time_ms=elapsed,
                        work_dir=work_dir,
                    )
                return SandboxResult(
                    success=False, files={},
                    error_type="RuntimeError",
                    error_message=(stderr or stdout or f"Podman exited with {returncode}").strip(),
                    traceback=None, execution_time_ms=elapsed, work_dir=work_dir,
                )
            return self._read_result(output_dir, work_dir, start_time)

        try:
            try:
                memory_limit = (
                    resource_limits.memory_bytes
                    if resource_limits is not None
                    else settings.sandbox_memory_limit
                )
                cpu_millis = (
                    resource_limits.cpu_millis
                    if resource_limits is not None
                    else 1000
                )
                pids_limit = (
                    resource_limits.pids
                    if resource_limits is not None
                    else 128
                )
                output_bytes = (
                    resource_limits.output_bytes
                    if resource_limits is not None
                    else 64 * 1024 * 1024
                )
                tmpfs_bytes = (
                    min(
                        768 * 1024 * 1024,
                        max(64 * 1024 * 1024, resource_limits.memory_bytes // 2),
                    )
                    if resource_limits is not None
                    else 64 * 1024 * 1024
                )
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("execution cancelled before container creation")
                container = client.containers.run(
                    image=self.image_ref,
                    **({"environment": {"FREECAD_ALLOW_PROGRAMS": "0"}} if not settings.freecad_allow_programs else {}),
                    detach=True,
                    volumes={
                        str(input_dir): {"bind": "/sandbox/input", "mode": "ro"},
                        str(output_dir): {"bind": "/sandbox/output", "mode": "rw"},
                    },
                    network_mode="none",
                    mem_limit=memory_limit,
                    nano_cpus=cpu_millis * 1_000_000,
                    # === Hardening: the container runs untrusted LLM-generated code ===
                    # rootfs is read-only; the only writable paths are the rw output mount
                    # and an in-memory /tmp (CadQuery/OCP scratch space). This blocks an
                    # escaped payload from persisting to or tampering with the image.
                    read_only=True,
                    tmpfs={"/tmp": f"rw,size={tmpfs_bytes},noexec,nosuid"},
                    # drop every Linux capability — sandbox needs none of them
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges"],
                    # bound process count (fork-bomb) and open files / file size
                    pids_limit=pids_limit,
                    ulimits=[
                        docker.types.Ulimit(name="nofile", soft=256, hard=512),
                        docker.types.Ulimit(
                            name="fsize",
                            soft=output_bytes,
                            hard=output_bytes,
                        ),
                    ],
                )
            except docker.errors.DockerException as e:
                # Failed to even start the container (API error, OOM, bad config).
                return SandboxResult(
                    success=False, files={},
                    error_type="DockerError",
                    error_message=f"无法启动沙箱容器: {e}",
                    traceback=None,
                    execution_time_ms=int((time.time() - start_time) * 1000),
                    work_dir=work_dir,
                )

            if cancel_event is not None:
                with self._active_lock:
                    self._active_containers[id(cancel_event)] = container
                if cancel_event.is_set():
                    self._cancel_execution(cancel_event)
            # Wait for completion
            try:
                completion = container.wait(timeout=effective_timeout)
                reload_state = getattr(container, "reload", None)
                if callable(reload_state):
                    reload_state()
                state = getattr(container, "attrs", {}).get("State", {})
                if isinstance(state, dict) and state.get("OOMKilled") is True:
                    return SandboxResult(
                        success=False,
                        files={},
                        error_type="OOMError",
                        error_message="Execution exceeded the sandbox memory limit",
                        traceback=None,
                        execution_time_ms=int((time.time() - start_time) * 1000),
                        work_dir=work_dir,
                    )
                if not (output_dir / "result.json").exists():
                    read_logs = getattr(container, "logs", None)
                    logs = read_logs(tail=100) if callable(read_logs) else b""
                    if isinstance(logs, bytes):
                        logs = logs.decode("utf-8", errors="replace")
                    exit_code = completion.get("StatusCode") if isinstance(completion, dict) else None
                    return SandboxResult(success=False, files={},
                        error_type="SandboxProtocolError" if exit_code == 0 else "RuntimeError",
                        error_code="sandbox_protocol_error" if exit_code == 0 else None,
                        error_message=f"No result.json produced; sandbox exited ({exit_code}): {str(logs)[-2000:]}",
                        traceback=None, execution_time_ms=int((time.time()-start_time)*1000), work_dir=work_dir)
            except Exception as exc:
                try:
                    container.kill()
                except Exception:
                    pass
                cancelled = cancel_event is not None and cancel_event.is_set()
                timed_out = effective_timeout is not None and _is_timeout_exception(exc)
                return SandboxResult(
                    success=False, files={},
                    error_type="CancelledError" if cancelled else "TimeoutError" if timed_out else "DockerError",
                    error_message=("Execution cancelled" if cancelled else
                        f"Execution timed out after {effective_timeout}s" if timed_out else
                        f"Container wait failed: {type(exc).__name__}: {exc}"),
                    traceback=None, execution_time_ms=int((time.time()-start_time)*1000), work_dir=work_dir,
                )
        finally:
            if cancel_event is not None:
                with self._active_lock:
                    self._active_containers.pop(id(cancel_event), None)
            if container:
                try:
                    container.remove(force=True)
                except Exception:
                    pass

        return self._read_result(output_dir, work_dir, start_time)

    def _read_result(self, output_dir: Path, work_dir: Path, start_time: float) -> SandboxResult:
        elapsed = int((time.time() - start_time) * 1000)

        result_path = output_dir / "result.json"
        try:
            limit = 4 * 1024 * 1024  # control metadata, distinct from declared CAD artifacts
            # Compare the opened file to the entry even on hosts without O_NOFOLLOW.
            declared = result_path.lstat()
            if not stat.S_ISREG(declared.st_mode):
                raise ValueError("expected a regular result file")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(result_path, flags)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not os.path.samestat(declared, info) or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    raise ValueError("expected a bounded regular result file")
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("sandbox result exceeded its limit")
            result_data = json.loads(raw)
            if not isinstance(result_data, dict) or result_data.get("status") not in ("success", "error"):
                raise ValueError("invalid sandbox result status")
            files = {}
            structured = result_data.get("error")
            if result_data["status"] == "success":
                entries = result_data.get("files")
                if not isinstance(entries, dict):
                    raise ValueError("invalid sandbox output declaration")
                for role, value in entries.items():
                    if not isinstance(value, str) or not role or not value or chr(0) in value:
                        raise ValueError("invalid sandbox output name")
                    path = Path(value)
                    if path.name in ("", ".", "..") or path.parent not in (Path("."), Path("/sandbox/output")):
                        raise ValueError("invalid sandbox output path")
                    output = output_dir / path.name
                    if not stat.S_ISREG(output.lstat().st_mode):
                        raise ValueError("declared output must be a regular file")
                    files[role] = output
            elif structured is not None:
                if (not isinstance(structured, dict) or structured.get("schema_version") != "mcad-error.v1"
                        or not isinstance(structured.get("code"), str) or not isinstance(structured.get("message"), str)
                        or not isinstance(structured.get("details", {}), dict)):
                    raise ValueError("invalid structured sandbox error")
            elif not all(isinstance(result_data.get(key), str) for key in ("error_type", "error_message")):
                raise ValueError("invalid sandbox error description")
            if result_data.get("traceback") is not None and not isinstance(result_data["traceback"], str):
                raise ValueError("invalid sandbox traceback")
        except (OSError, ValueError, RecursionError) as exc:
            return SandboxResult(
                success=False, files={}, error_type="SandboxProtocolError",
                error_code="sandbox_protocol_error",
                error_message=f"Invalid sandbox result: {type(exc).__name__}",
                traceback=None, execution_time_ms=elapsed, work_dir=work_dir,
            )

        if result_data["status"] == "success":
            return SandboxResult(
                success=True,
                files=files,
                error_type=None,
                error_message=None,
                traceback=None,
                execution_time_ms=elapsed,
                work_dir=work_dir,
            )
        return SandboxResult(
            success=False,
            files={},
            error_type="StructuredExecutionError" if structured is not None else result_data["error_type"],
            error_message=structured["message"] if structured is not None else result_data["error_message"],
            traceback=result_data.get("traceback"),
            execution_time_ms=elapsed,
            work_dir=work_dir,
            error_code=structured["code"] if structured is not None else None,
            error_details=dict(structured) if structured is not None else {},
        )
