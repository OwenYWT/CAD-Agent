"""Public HTTP/Worker/FreeCAD path using the plate created by work_order_plate_kernel."""

import base64
import hashlib
import io
import json
import os
import time
import zipfile
from pathlib import Path
from uuid import uuid4

import httpx
from cloud_document_acceptance import BASE, call, wait_task, commit


def main():
    root = Path(os.environ["CAD_PILOT_DIR"])
    owner = json.loads(Path(os.environ["CAD_NATIVE_E2E_PRIVATE"]).read_text())["owner"]
    client = httpx.Client(
        headers={"Authorization": "Bearer " + owner["token"]}, timeout=90
    )
    raw = (root / "pilot.FCStd").read_bytes()
    form = dict(
        session_id=str(uuid4()), panel_id=str(uuid4()), idempotency_key=str(uuid4())
    )
    imported = call(
        client,
        "POST",
        "/api/documents/imports",
        data=form,
        files={"file": ("fixture.FCStd", raw, "application/octet-stream")},
        expected=202,
    )
    wf = imported["workflow_run_id"]
    first = wait_task(client, wf)
    commit(client, first)
    path = "/api/documents/" + str(imported["branch_id"])
    doc = call(client, "GET", path)
    assert doc["import_source"] == dict(
        filename="fixture.FCStd",
        format="fcstd",
        sha256=hashlib.sha256(raw).hexdigest(),
        source_length_unit="mm",
        model_length_unit="mm",
    ), doc["import_source"]
    base = doc["head_revision_id"]
    spec = {
        "work_order": "Internal independent plate inspection",
        "filename_stem": "Pilot-100",
        "required_formats": ["fcstd", "step", "bom_csv", "pdf"],
        "required_fields": ["part_number", "material", "finish"],
    }

    def edit(expected):
        return {
            "action": "parameters.update",
            "work_order": spec,
            "expected_base_revision_id": base,
            "expected_state_version": doc["state_version"],
            "idempotency_key": str(uuid4()),
            "modification": {
                "expected_state_sha256": doc["parameter_state_sha256"],
                "parameter_updates": [{"parameter_id": "Plate.Length", "value": 100}],
                "preserve": [
                    "Plate.Height",
                    "LeftHole.Radius",
                    "RightHole.Radius",
                    "Result.XMin",
                ],
                "expected_linkage": [
                    {"parameter_id": "RightHole.XMin", "value": expected},
                    {"parameter_id": "Result.XLength", "value": 100},
                ],
            },
        }

    wrong = call(client, "POST", path + "/operations", json=edit(72), expected=202)
    failed = wait_task(client, wrong["workflow_run_id"])
    cs = failed["change_set"]["id"]
    review = call(client, "GET", "/api/change-sets/" + cs)
    assert any(
        c["quantity"] == "RightHole.XMin"
        and c["status"] == "failed"
        and c["after"] == 87
        for c in review["validation_summary"]["modification_checks"]
    )
    blocked = client.post(
        BASE + "/api/change-sets/" + cs + "/accept", json={"note": "negative control"}
    )
    assert 400 <= blocked.status_code < 500, blocked.text
    assert call(client, "GET", path)["head_revision_id"] == base
    call(
        client,
        "POST",
        "/api/change-sets/" + cs + "/reject",
        json={"note": "Correct expected linkage on original base"},
    )
    right = call(client, "POST", path + "/operations", json=edit(87), expected=202)
    modified = wait_task(client, right["workflow_run_id"])
    change = commit(client, modified)
    reviewed = call(client, "GET", "/api/change-sets/" + change)
    checks = reviewed["validation_summary"]["modification_checks"]
    assert len(checks) == 7 and all(c["status"] == "passed" for c in checks), checks
    call(client, "POST", path + "/operations", json=edit(87), expected=409)
    saved = call(client, "GET", path)
    assert (
        saved["import_source"] == doc["import_source"]
        and saved["head_revision_id"] != base
    )
    assert saved["work_order"] == spec
    checklist = {
        **spec,
        "reviewed_revision_id": saved["head_revision_id"],
        "reviewed_fcstd_sha256": saved["fcstd"]["sha256"],
        "reviewed_component_names": [],
        "fields": {
            "part_number": "QA-PLATE",
            "material": "6061 (test input)",
            "finish": "as machined (test input)",
        },
        "source": "Internal fixture specification",
        "review_note": "Checked fixture procurement fields against internal specification",
    }
    payload = {
        "release_name": "Plate acceptance",
        "expected_revision_id": saved["head_revision_id"],
        "expected_state_version": saved["state_version"],
        "idempotency_key": str(uuid4()),
        "checklist": checklist,
    }
    call(
        client,
        "POST",
        path + "/releases",
        json={k: v for k, v in payload.items() if k != "checklist"},
        expected=422,
    )
    reduced = {**checklist, "required_formats": ["fcstd", "step"]}
    call(
        client,
        "POST",
        path + "/releases",
        json={**payload, "checklist": reduced},
        expected=422,
    )
    call(client, "POST", path + "/releases", json=payload, expected=422)
    # Independently specified drawing supplied by the tester, outside CAD generation.
    from matplotlib.figure import Figure
    from matplotlib.patches import Circle, Rectangle

    fig = Figure(figsize=(7, 4))
    axis = fig.subplots()
    axis.add_patch(Rectangle((0, 0), 100, 30, fill=False))
    for x in (10, 90):
        axis.add_patch(Circle((x, 15), 3, fill=False))
    axis.set(
        xlim=(-10, 110),
        ylim=(-12, 45),
        aspect="equal",
        title="QA-PLATE | 100 x 30 x 5 mm",
    )
    axis.set_xlabel("Two through holes, diameter 6 mm, pitch 80 mm, end insets 10 mm")
    buf = io.BytesIO()
    fig.savefig(buf, format="pdf")
    pdf = buf.getvalue()
    payload["drawing"] = {
        "filename": "fixture.pdf",
        "source": "Independent internal fixture sheet",
        "dimension_review": "Internal fixture sheet checked against 100 x 30 x 5 mm, 6 mm holes on 80 mm pitch",
        "content_base64": base64.b64encode(pdf).decode(),
    }
    call(
        client,
        "POST",
        path + "/releases",
        json={**payload, "checklist": {**checklist, "reviewed_revision_id": base}},
        expected=422,
    )
    call(
        client,
        "POST",
        path + "/releases",
        json={**payload, "checklist": {**checklist, "fields": {"material": "6061"}}},
        expected=422,
    )
    corrupt = call(
        client,
        "POST",
        path + "/releases",
        json={
            **payload,
            "release_name": "Unreadable PDF negative control",
            "idempotency_key": str(uuid4()),
            "drawing": {
                **payload["drawing"],
                "content_base64": base64.b64encode(
                    b"%PDF-1.4\nno pages\n%%EOF"
                ).decode(),
            },
        },
        expected=202,
    )
    for _ in range(120):
        bad = next(
            r
            for r in call(client, "GET", path + "/releases")["releases"]
            if r["release_id"] == corrupt["release_id"]
        )
        if bad["status"] == "failed":
            break
        assert bad["status"] not in {"succeeded", "timed_out", "cancelled"}, bad
        time.sleep(1)
    assert (
        bad["status"] == "failed" and bad["error_code"] == "release_drawing_unreadable"
    ), bad
    release = call(client, "POST", path + "/releases", json=payload, expected=202)
    assert (
        call(client, "POST", path + "/releases", json=payload, expected=202)[
            "release_id"
        ]
        == release["release_id"]
    )
    for _ in range(120):
        releases = call(client, "GET", path + "/releases")["releases"]
        status = next(r for r in releases if r["release_id"] == release["release_id"])
        if status["status"] == "succeeded":
            break
        assert status["status"] not in {"failed", "cancelled", "timed_out"}, status
        time.sleep(2)
    detail = call(client, "GET", path + "/releases/" + release["release_id"])
    package = client.get(BASE + detail["artifacts"]["engineering_bundle"]["url"])
    package.raise_for_status()
    assert (
        hashlib.sha256(package.content).hexdigest()
        == detail["artifacts"]["engineering_bundle"]["sha256"]
    )
    (root / "delivery.zip").write_bytes(package.content)
    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["source"]["revision_id"] == saved["head_revision_id"]
        assert json.loads(archive.read("bom.json"))["instance_count"] == 1
        assert (
            archive.read("Pilot-100.pdf") == pdf
            and manifest["delivery"]["drawing"]["sha256"]
            == hashlib.sha256(pdf).hexdigest()
        )
        assert (
            manifest["delivery"]["downstream_acceptance"] == "unverified"
            and manifest["delivery"]["reviewed_by"]
        )
    evidence = dict(
        import_workflow=wf,
        document_id=doc["document_id"],
        original_sha256=hashlib.sha256(raw).hexdigest(),
        expected_failure=wrong["workflow_run_id"],
        rejected_change_set_id=cs,
        blocked_accept_status=blocked.status_code,
        failed_checks=[
            c for c in review["validation_summary"]["modification_checks"]
            if c["status"] != "passed"
        ],
        workflow_id=right["workflow_run_id"],
        change_set_id=change,
        base_revision_id=base,
        revision_id=saved["head_revision_id"],
        release_id=release["release_id"],
        unreadable_drawing_release=corrupt["release_id"],
        unreadable_drawing_error=bad["error_code"],
        checks=checks,
        package_sha256=hashlib.sha256(package.content).hexdigest(),
        manifest=manifest,
    )
    (root / "http-evidence.json").write_text(json.dumps(evidence, indent=2))
    print(
        "PILOT_HTTP="
        + json.dumps(
            {k: v for k, v in evidence.items() if k not in {"manifest", "checks"}}
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
