"""Revision-bound manufacturing attachments for a native release."""

from configparser import ConfigParser
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
from xml.sax.saxutils import escape

import FreeCAD as App
import TechDraw

from freecad_state_projector import precise_bounds
from freecad_engineering import EngineeringError


def _run(args, directory):
    # FreeCAD's AppImage exports its own Qt/Python library paths. System CLI
    # tools must resolve libraries from their own Debian installation.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH"}
    }
    try:
        return subprocess.run(
            args,
            cwd=directory,
            env=env,
            # The enclosing engineering job allows 300 s, including packaging.
            timeout=240,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, "stderr", "") or str(exc))[-500:]
        raise EngineeringError(
            "release_manufacturing_failed", f"{Path(args[0]).name}: {detail}"
        ) from exc


def machining_draft(shape, stem, directory, source, material, stock):
    from tempfile import TemporaryDirectory

    box = precise_bounds(shape)
    # The table describes measured full cylindrical faces. Holes fractured at
    # seams or counterbores require review along with threads and tolerances.
    cylinders = []
    for face in shape.Faces:
        surface = face.Surface
        if surface.TypeId != "Part::GeomCylinder":
            continue
        u0, u1, v0, v1 = face.ParameterRange
        if abs(u1 - u0 - 2 * math.pi) > 1e-6:
            continue
        u, v = (u0 + u1) / 2, (v0 + v1) / 2
        if face.normalAt(u, v).dot(face.valueAt(u, v) - surface.Center) >= 0:
            continue
        cylinders.append(
            (
                2 * surface.Radius,
                tuple(surface.Center + surface.Axis * v),
                tuple(surface.Axis),
                abs(v1 - v0),
            )
        )
    catalog = Path("/opt/cad-agent/default_knowledge.json")
    rows = json.loads(catalog.read_bytes())["nodes"]
    # Accept the full catalog label or its explicit alloy and temper. Bare
    # series numbers do not certify a temper or a corresponding material card.
    clean = str(material).strip().casefold()
    entry = next(
        (
            r
            for r in rows
            if r["type"] == "material"
            and (
                clean == r["name"].casefold()
                or r["name"].endswith(" 铝合金")
                and clean == r["name"].split()[0].casefold()
            )
        ),
        None,
    )
    material_data = {"name": material, "stock": stock, "volume_mm3": shape.Volume}
    if entry and (density := entry["properties"].get("density")):
        material_data.update(
            catalog_id=entry["id"],
            catalog_sha256=hashlib.sha256(catalog.read_bytes()).hexdigest(),
            density_g_cm3=density,
            estimated_mass_g=shape.Volume * density / 1000,
        )
    text_rows = [
        f"零件 {stem}　修订 {source['revision_id']}　单位 mm",
        f"材料 {material}　毛坯 {stock or '待确认'}",
        f"成品包络 X {box.XLength:.3f}　Y {box.YLength:.3f}　Z {box.ZLength:.3f}",
        "圆柱孔面　直径 / 模型坐标轴段中点 X Y Z / 孔轴方向 / 轴向长度（mm）",
    ]
    for diameter, center, axis, length in cylinders:
        text_rows.append(
            f"Ø{diameter:.3f}　 /　"
            + "　".join(f"{x:.3f}" for x in center)
            + "　 /　"
            + "　".join(f"{x:.2f}" for x in axis)
            + f"　 /　{length:.3f}"
        )
    text_rows.extend(
        [
            "待审图　螺纹、尺寸公差、表面处理及装夹基准须由工单复核。",
            f"FCStd SHA-256　{source['fcstd_sha256']}",
        ]
    )
    width, height = 280, 78 + len(text_rows) * 5
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}mm" height="{height}mm" viewBox="0 0 {width} {height}">',
        "<style>text{font-family:sans-serif;font-size:3px}</style>",
    ]
    for index, (label, axis, angle) in enumerate(
        [
            ("俯视 XY", (1, 0, 0), 0),
            ("正视 XZ", (1, 0, 0), -90),
            ("侧视 YZ", (1, 1, 1), -120),
        ]
    ):
        view = shape.copy()
        view.rotate(App.Vector(), App.Vector(*axis), angle)
        b = precise_bounds(view)
        scale = min(81 / b.XLength, 54 / b.YLength)
        cx, cy = b.Center.x, b.Center.y
        x = 49 + index * 91
        svg.append(
            f'<text x="{x}" y="8" text-anchor="middle">{label}</text>'
            f'<g transform="translate({x} 38) scale({scale}) translate({-cx} {cy})">'
        )
        projection = TechDraw.projectToSVG(view, App.Vector(0, 0, 1))
        svg.extend(
            [
                projection.replace(
                    'stroke-width="1.0"', f'stroke-width="{0.24 / scale}"'
                ),
                "</g>",
            ]
        )
    for i, line in enumerate(text_rows):
        svg.append(f'<text x="7" y="{74 + 5 * i}">{escape(line)}</text>')
    svg.append("</svg>")
    pdf = directory / f"{stem}.draft.pdf"
    with TemporaryDirectory() as temp:
        drawing = Path(temp) / "drawing.svg"
        drawing.write_text("".join(svg), encoding="utf-8")
        _run(
            [
                "/usr/bin/rsvg-convert",
                "--format",
                "pdf",
                "--output",
                str(pdf),
                str(drawing),
            ],
            directory,
        )
    if not pdf.is_file() or pdf.read_bytes()[:5] != b"%PDF-":
        raise EngineeringError("release_drawing_failed", "未生成可读取的 PDF 草图")
    return material_data, pdf


def slice_preview(stl, directory, profile, source, bounds):
    nozzle = profile.get("nozzle_diameter_mm")
    layer = profile.get("layer_height_mm")
    bed = profile.get("build_volume_mm") or []
    if (
        profile.get("process") != "fdm"
        or len(bed) != 3
        or not all(
            isinstance(v, (float, int))
            and not isinstance(v, bool)
            and math.isfinite(v)
            and v > 0
            for v in [layer, nozzle, *bed]
        )
        or layer > nozzle
    ):
        raise EngineeringError(
            "release_slice_profile", "FDM 切片需要有效的喷嘴、层高和三轴成形尺寸"
        )
    if any(
        size > limit + 1e-6
        for size, limit in zip([bounds.XLength, bounds.YLength, bounds.ZLength], bed)
    ):
        raise EngineeringError(
            "release_slice_build_volume", "当前打印方向下的零件尺寸超出成形空间"
        )
    material = str(profile.get("material", "")).strip().upper()
    if material not in {"PLA", "PETG"}:
        raise EngineeringError("release_slice_profile", "参考切片仅提供 PLA 和 PETG 配置，请核对耗材")
    # Use the slicer's generic thermal and flow settings, never printer-specific start scripts.
    presets = ConfigParser(interpolation=None, strict=False)
    presets.read("/usr/share/PrusaSlicer/profiles/PrusaResearch.ini")
    try:
        filament = presets[f"filament:Generic {material}"]
        values = {**presets["filament:" + filament["inherits"]], **filament}
        settings = {key: values[key] for key in (
            "filament_type", "temperature", "first_layer_temperature", "bed_temperature",
            "first_layer_bed_temperature", "filament_max_volumetric_speed", "filament_density",
        )}
    except KeyError as exc:
        raise EngineeringError("release_slice_profile", f"切片器缺少完整的 {material} 配置") from exc
    if settings["filament_type"] != material:
        raise EngineeringError("release_slice_profile", "切片器耗材配置与所选材料不符")
    gcode = directory / "reference-preview.gcode"
    args = [
        "/usr/bin/prusa-slicer",
        "--export-gcode",
        *(f"--{key.replace('_', '-')}={value}" for key, value in settings.items()),
        "--nozzle-diameter",
        str(nozzle),
        "--layer-height",
        str(layer),
        "--first-layer-height",
        str(layer),
        "--filament-diameter",
        "1.75",
        "--perimeters",
        "3",
        "--fill-density",
        "12%",
        "--no-support-material",
        "--bed-shape",
        f"0x0,{bed[0]}x0,{bed[0]}x{bed[1]},0x{bed[1]}",
        "--center",
        f"{bed[0] / 2},{bed[1] / 2}",
        "--output",
        str(gcode),
        str(stl),
    ]
    _run(args, directory)
    if not gcode.is_file() or gcode.stat().st_size > 100 * 1024 * 1024:
        raise EngineeringError("release_slice_size", "切片输出缺失或超出文件预算")
    heights, extrusion, digest, version = [], False, hashlib.sha256(), None
    estimates = {}
    emitted = {}
    with gcode.open("rb") as stream:
        for line in stream:
            digest.update(line)
            if line.startswith(b"; generated by PrusaSlicer"):
                version = (
                    line.decode()
                    .strip()
                    .split(" on ")[0]
                    .removeprefix("; generated by ")
                )
            if line.startswith(b"; "):
                key, _, value = line[2:].partition(b" = ")
                if key.decode(errors="replace") in settings:
                    emitted[key.decode()] = value.strip().decode()
            if line.startswith(b";Z:"):
                heights.append(float(line[3:]))
            if match := re.fullmatch(
                rb"; filament used \[(mm|cm3|g)\] = (\d+(?:\.\d+)?)\s*", line
            ):
                estimates["filament_" + match[1].decode()] = float(match[2])
            if line.startswith(b"; estimated printing time (normal mode) = "):
                estimates["time"] = line.decode().split(" = ", 1)[1].strip()
            if (
                line.startswith(b"G1 ")
                and re.search(rb" E[0-9]", line)
                and (b" X" in line or b" Y" in line)
            ):
                extrusion = True
    if emitted != settings:
        raise EngineeringError("release_slice_profile", "生成刀路中的耗材参数与切片配置不一致")
    if (
        not version
        or not heights
        or not extrusion
        or any(
            not math.isfinite(z) or z <= previous or z - previous > layer + 1e-4
            for previous, z in zip([0, *heights[:-1]], heights)
        )
        or abs(heights[-1] - bounds.ZLength) > layer + 1e-4
    ):
        raise EngineeringError(
            "release_slice_invalid", "切片没有可核验的分层和挤出刀路"
        )
    report = {
        "source": source,
        "stl_sha256": hashlib.sha256(stl.read_bytes()).hexdigest(),
        "gcode_sha256": digest.hexdigest(),
        "slicer": version,
        "layers": len(heights),
        "last_layer_z_mm": heights[-1],
        "profile": profile,
        "settings": args[2:-3],
        "slicer_estimates": estimates,
        "scope": "无支撑参考切片。请按实际打印机和耗材复核参数及逐层刀路。",
    }
    path = directory / "slicing-report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return path, gcode
