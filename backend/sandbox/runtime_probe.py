"""Verify the pinned CAD worker by creating, rendering and reopening real artifacts."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Sequence


LOCK_PATH = Path("/opt/cad-agent/runtime-lock.json")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ProbeFailure(RuntimeError):
    pass


def _run(command: Sequence[str], *, cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        env={
            **os.environ,
            "HOME": str(cwd),
            "MPLCONFIGDIR": str(cwd / ".mpl"),
            "XDG_CACHE_HOME": str(cwd / ".cache"),
            "NUMBA_CACHE_DIR": str(cwd / ".numba"),
            "TMPDIR": str(cwd),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ProbeFailure(f"{' '.join(command)} failed: {detail[-4000:]}")
    return completed


def _require_file(path: Path, *, minimum_bytes: int = 32) -> Path:
    if not path.is_file():
        raise ProbeFailure(f"required artifact was not produced: {path}")
    if path.stat().st_size < minimum_bytes:
        raise ProbeFailure(f"artifact is unexpectedly small: {path}")
    return path



def _load_lock() -> dict[str, Any]:
    if not LOCK_PATH.is_file():
        raise ProbeFailure(f"runtime lock is missing: {LOCK_PATH}")
    return json.loads(LOCK_PATH.read_text(encoding="utf-8"))


def _verify_versions(lock: dict[str, Any]) -> dict[str, str]:
    if shutil.which("Xvfb") is None:
        raise ProbeFailure("FreeCAD GUI API requires Xvfb")
    if not Path("/etc/fonts/fonts.conf").is_file():
        raise ProbeFailure("FreeCAD annotation fonts require Fontconfig")
    if sys.version.split()[0] != lock["python"]["version"]:
        raise ProbeFailure(
            f"Python version mismatch: {sys.version.split()[0]} != {lock['python']['version']}"
        )

    versions = {"python": sys.version.split()[0]}
    for package, expected in lock["python"]["packages"].items():
        actual = importlib.metadata.version(package)
        versions[package] = actual
        if actual != expected:
            raise ProbeFailure(f"{package} version mismatch: {actual} != {expected}")

    freecad_probe = _run(
        [
            lock["freecad"]["command"],
            "-c",
            "import FreeCAD as App; print('.'.join(App.Version()[:3]))",
        ],
        cwd=Path("/tmp"),
        timeout=30,
    )
    freecad_version = freecad_probe.stdout.strip()
    versions["freecad"] = freecad_version
    if freecad_version != lock["freecad"]["version"]:
        raise ProbeFailure(
            f"FreeCAD version mismatch: {freecad_version} != {lock['freecad']['version']}"
        )

    return versions



def _probe_python_cad(work: Path) -> dict[str, Path]:
    import cadquery as cq
    import ezdxf
    import trimesh
    from build123d import Box

    cadquery_shape = cq.Workplane("XY").box(12, 8, 4).faces(">Z").hole(2)
    if cadquery_shape.val().Volume() <= 0:
        raise ProbeFailure("CadQuery generated empty geometry")

    build123d_shape = Box(12, 8, 4)
    if float(build123d_shape.volume) <= 0:
        raise ProbeFailure("build123d generated empty geometry")

    cadquery_step = work / "cadquery.step"
    cadquery_stl = work / "cadquery.stl"
    cadquery_svg = work / "cadquery.svg"
    cq.exporters.export(cadquery_shape, str(cadquery_step), exportType="STEP")
    cq.exporters.export(cadquery_shape, str(cadquery_stl), exportType="STL")
    cq.exporters.export(cadquery_shape, str(cadquery_svg), exportType="SVG")

    dxf_path = work / "probe.dxf"
    drawing = ezdxf.new()
    drawing.modelspace().add_circle((4, 4), 2)
    drawing.saveas(dxf_path)
    from visual_render import render_four_views
    views, _ = render_four_views(cadquery_stl, work, width=320, height=240)
    cad_png = views["isometric"]

    imported = cq.importers.importStep(str(cadquery_step))
    if not imported.val().Solids():
        raise ProbeFailure("CadQuery could not re-import its STEP artifact")
    stl_mesh = trimesh.load_mesh(cadquery_stl, force="mesh")
    if stl_mesh.is_empty or len(stl_mesh.faces) == 0:
        raise ProbeFailure("trimesh found no faces in the STL artifact")
    multibody_stl = work / "cadquery-multibody.stl"
    multibody = cq.Compound.makeCompound([
        cq.Workplane("XY").box(4, 4, 4).val(),
        cq.Workplane("XY").box(4, 4, 4).translate((10, 0, 0)).val(),
    ])
    cq.exporters.export(multibody, str(multibody_stl), exportType="STL")
    multibody_mesh = trimesh.load_mesh(multibody_stl, force="mesh", process=False)
    multibody_mesh.merge_vertices(digits_vertex=8)
    multibody_mesh.process(validate=True)
    if len(multibody_mesh.split(only_watertight=False)) != 2:
        raise ProbeFailure("trimesh could not split a two-solid STL artifact")
    if len(ezdxf.readfile(dxf_path).modelspace().query("CIRCLE")) != 1:
        raise ProbeFailure("DXF round trip lost the probe circle")
    ET.parse(cadquery_svg)
    if _require_file(cad_png, minimum_bytes=100).read_bytes()[:8] != PNG_SIGNATURE:
        raise ProbeFailure("CAD snapshot is not a PNG")

    return {
        "step": _require_file(cadquery_step),
        "stl": _require_file(cadquery_stl),
        "svg": _require_file(cadquery_svg),
        "dxf": _require_file(dxf_path),
        "cad_snapshot": cad_png,
    }



def run_probe(output_dir: Path) -> dict[str, Any]:
    lock = _load_lock()
    versions = _verify_versions(lock)
    output_dir.mkdir(parents=True, exist_ok=True)
    artifacts = _probe_python_cad(output_dir)
    freecad_process = _run(
        [
            lock["freecad"]["command"],
            "-c",
            (
                "exec(compile(open('/opt/cad-agent/freecad_runtime_probe.py', "
                "encoding='utf-8').read(), "
                "'/opt/cad-agent/freecad_runtime_probe.py', 'exec'))"
            ),
        ],
        cwd=output_dir,
        timeout=300,
    )
    freecad_probe = None
    for line in reversed(freecad_process.stdout.splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            freecad_probe = candidate
            break
    if (
        freecad_probe is None
        or freecad_probe.get("schema_version") != "mcad-runtime-probe.v2"
    ):
        raise ProbeFailure("FreeCAD operation probe returned no valid v2 result")
    checks = list(freecad_probe.get("checks") or ())
    if not checks or any(check.get("status") != "passed" for check in checks):
        raise ProbeFailure("FreeCAD operation probe did not pass every check")
    return {
        "status": "success",
        "schema_version": "mcad-runtime-probe.v2",
        "runtime_lock_sha256": hashlib.sha256(
            LOCK_PATH.read_bytes()
        ).hexdigest(),
        "versions": versions,
        "checks": checks,
        "artifacts": {
            name: {
                "path": str(path),
                "size_bytes": path.stat().st_size,
            }
            for name, path in artifacts.items()
        },
        "verified_operations": [check["id"] for check in checks],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe the complete immutable MCAD runtime")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    temporary: tempfile.TemporaryDirectory[str] | None = None
    try:
        if args.output_dir is None:
            temporary = tempfile.TemporaryDirectory(prefix="mcad-runtime-probe-")
            output_dir = Path(temporary.name)
        else:
            output_dir = args.output_dir.expanduser().resolve()
            if output_dir.exists():
                shutil.rmtree(output_dir)
        result = run_probe(output_dir)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True) if args.json else result)
        return 0
    except Exception as exc:
        failure = {"status": "error", "error_type": type(exc).__name__, "message": str(exc)}
        print(json.dumps(failure, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 1
    finally:
        if temporary is not None:
            temporary.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
