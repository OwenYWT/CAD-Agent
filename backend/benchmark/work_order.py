"""Join an external pilot record to native CAD inputs, live evaluations and an optional release."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.evaluation.resource_cost import build_resource_cost

Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]
Minutes = Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Labor(Record):
    baseline: Minutes | None = None
    baseline_method: Text | None = None
    same_scope_evidence: Text | None = None
    operation: Minutes | None = None
    review: Minutes | None = None
    rework: Minutes | None = None
    handoff: Minutes | None = None
    timing_evidence: Text | None = None

    def savings(self):
        assisted = [self.operation, self.review, self.rework, self.handoff]
        if self.timing_evidence and all(v is not None for v in assisted):
            total = sum(assisted)
        else:
            total = None
        net = None
        if (
            self.baseline is not None
            and self.same_scope_evidence
            and self.baseline_method
            and total is not None
        ):
            net = self.baseline - total
        return {
            "assisted_minutes": total,
            "net_saved_minutes": net,
            "net_saved_fraction": net / self.baseline
            if net is not None and self.baseline > 0
            else None,
        }


class Payment(Record):
    kind: Literal["service", "implementation", "software"]
    amount: Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    receipt: Text


class PilotCase(Record):
    case_id: Text
    origin: Literal["internal_test", "customer"]
    customer_alias: Text | None = None
    task_family: Text
    request_source: Text
    original_cad_version: Text | None = None
    input_version: Text
    input_sha256: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    code_commit: Annotated[str, Field(pattern="^[0-9a-f]{40}$")]
    targets: list[Text] = Field(min_length=1)
    preserve: list[Text]
    expected_linkage: list[Text]
    deliverables: list[Text] = Field(min_length=1)
    workflow_ids: list[UUID]
    release_id: UUID | None = None
    release_sha256: Annotated[str, Field(pattern="^[0-9a-f]{64}$")] | None = None
    acceptance: Literal["accepted", "returned", "partial", "skipped", "pending"]
    reviewer: Text | None = None
    decision_evidence: Text | None = None
    reason: Text | None = None
    repeat_use_evidence: Text | None = None
    payments: list[Payment] | None = None
    labor_minutes: Labor

    @model_validator(mode="after")
    def evidence_required(self):
        if self.origin == "customer" and not self.customer_alias:
            raise ValueError("a customer case requires a customer alias")
        if len(set(self.workflow_ids)) != len(self.workflow_ids):
            raise ValueError("duplicate workflow in case")
        if bool(self.release_id) != bool(self.release_sha256):
            raise ValueError(
                "record both the release ID and the authenticated archive digest"
            )
        if not self.workflow_ids and self.acceptance not in {"skipped", "pending"}:
            raise ValueError("an executed case requires at least one workflow")
        if self.acceptance in {"accepted", "partial", "returned"} and not (
            self.reviewer and self.decision_evidence
        ):
            raise ValueError("a decision requires an acceptance reviewer and evidence")
        if self.acceptance in {"partial", "returned", "skipped"} and not self.reason:
            raise ValueError("record why the task was partial, returned or skipped")
        return self


def case_report(case, input_file, evaluation_files, release=None):
    if sha256(input_file.read_bytes()).hexdigest() != case.input_sha256:
        raise ValueError("input file hash differs from the work order")
    runs = []
    imports = set()
    documents = set()
    for file in evaluation_files:
        raw = file.read_bytes()
        report = json.loads(raw)
        if report.get(
            "schema_version"
        ) != "cad-live-evaluation-report.v1" or not report.get("workflow_id"):
            raise ValueError("a live workflow evaluation report is required")
        started = next(
            (
                ev["payload"]
                for ev in report.get("timeline", [])
                if ev["event_type"] == "session_started"
            ),
            {},
        )
        if started.get("native_import_sha256"):
            imports.add(started["native_import_sha256"])
        if started.get("document_id"):
            documents.add(started["document_id"])
        runs.append(
            {
                **{
                    k: report.get(k)
                    for k in (
                        "evaluation_run_id",
                        "workflow_id",
                        "base_revision_id",
                        "candidate_build_id",
                        "candidate_revision_id",
                        "change_set_id",
                        "status",
                        "started_at",
                        "finished_at",
                    )
                },
                "errors": report.get("errors", []),
                "evidence": [
                    {
                        "evidence_id": ev["evidence_id"],
                        "artifact_sha256": ev.get("artifact_sha256"),
                    }
                    for ev in report.get("evidence", [])
                ],
                "decisions": [
                    {
                        "event": ev["event_type"],
                        "status": ev["payload"].get("status"),
                        "at": ev.get("occurred_at"),
                    }
                    for ev in report.get("timeline", [])
                    if ev["event_type"]
                    in {
                        "change_set_reviewed",
                        "change_set_rejected",
                        "revision_committed",
                        "revision_rolled_back",
                    }
                ],
                "report_sha256": sha256(raw).hexdigest(),
                "resource_cost": report.get("resource_cost")
                or build_resource_cost(report),
                "models": sorted(
                    {
                        model
                        for call in report.get("tool_calls", [])
                        if (model := call.get("model"))
                    }
                )
                or None,
            }
        )
    if [r["workflow_id"] for r in runs] != [str(v) for v in case.workflow_ids]:
        raise ValueError(
            "evaluation reports must match the work order workflows in order, including failed attempts"
        )
    if imports and imports != {case.input_sha256}:
        raise ValueError("workflow imported a different original file")
    if len(documents) > 1:
        raise ValueError("workflow reports belong to different documents")
    delivery = None
    if case.release_id and not release:
        raise ValueError("missing work order release archive")
    if release:
        if (
            release.stat().st_size > 129 * 1024 * 1024
            or sha256(release.read_bytes()).hexdigest() != case.release_sha256
        ):
            raise ValueError(
                "release archive differs from the checked delivery receipt"
            )
        with ZipFile(release) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if (
                sum(entry.file_size for entry in entries) > 128 * 1024 * 1024
                or len(names) != len(set(names))
                or any(Path(name).name != name for name in names)
            ):
                raise ValueError("invalid release file inventory or size")
            manifest = json.loads(archive.read("manifest.json"))
            files = manifest["files"]
            if sorted(archive.namelist()) != sorted(
                ["manifest.json", *(f["path"] for f in files)]
            ):
                raise ValueError("release inventory mismatch")
            for entry in files:
                raw = archive.read(entry["path"])
                if (
                    len(raw) != entry["size_bytes"]
                    or sha256(raw).hexdigest() != entry["sha256"]
                ):
                    raise ValueError("release file hash mismatch")
            source = manifest["source"]
            if (
                not runs
                or source["revision_id"] != runs[-1]["candidate_revision_id"]
                or documents - {source["document_id"]}
            ):
                raise ValueError("release is not from the final workflow revision")
            native = [item for item in files if item["role"] == "fcstd"]
            bom = json.loads(archive.read("bom.json"))
            if (
                len(native) != 1
                or native[0]["sha256"] != source["fcstd_sha256"]
                or bom["source"] != source
            ):
                raise ValueError("BOM or native file source mismatch")
            quantities = [row["quantity"] for row in bom["rows"]]
            if (
                not all(type(q) is int and q > 0 for q in quantities)
                or sum(quantities) != bom["instance_count"]
                or bom["instance_count"] != len(bom["instances"])
                or manifest["bom"]["instance_count"] != bom["instance_count"]
                or {r["kernel_name"] for r in bom["rows"]}
                != {i["kernel_name"] for i in bom["instances"]}
            ):
                raise ValueError("BOM rows differ from the native instance inventory")
            delivery = {
                "source": source,
                "release_id": str(case.release_id),
                "archive_sha256": case.release_sha256,
                "freecad_version": bom["generator"]["freecad_version"],
                "files": files,
            }
    return {
        "case": case.model_dump(mode="json"),
        "labor": case.labor_minutes.savings(),
        "workflows": runs,
        "delivery": delivery,
        "input_workflow_binding": "verified" if imports else "unverified",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--evaluation", type=Path, action="append", default=[])
    parser.add_argument("--release", type=Path)
    args = parser.parse_args()
    result = case_report(
        PilotCase.model_validate_json(args.case.read_bytes()),
        args.input,
        args.evaluation,
        args.release,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
