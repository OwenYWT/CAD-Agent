"""Strict visual-gate contracts and the external vision-provider boundary."""
from __future__ import annotations

import base64
import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator, model_serializer

from app.config import make_llm_client, settings
from app.contracts.provider_budget import ProviderPaused
from app.contracts.acceptance import AcceptanceContract, acceptance_outcome, measurement_feedback
from app.contracts.acceptance_v2 import decode_acceptance
from app.contracts.measurement_binding import verify_binding_identity
from app.validation.durable_geometry import DurableGeometryReport
from app.validation.gate_policy import geometry_preview_allowed
from app.llm import (
    get_last_chat_completion_provenance,
    reset_chat_completion_provenance,
)


class VisualRenderEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    view: Literal["front", "right", "top", "isometric"]
    filename: str = Field(min_length=1, max_length=255)
    object_key: str = Field(min_length=1, max_length=2048)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0)
    width: int = Field(gt=0, le=8192)
    height: int = Field(gt=0, le=8192)


class VisualJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    is_match: bool | None
    confidence: float = Field(ge=0, le=1)
    issues: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    coverage: dict[str, Literal["passed", "failed", "indeterminate"]] | None = None

    @model_serializer(mode="wrap")
    def preserve_evidence(self, handler):
        result = handler(self)
        if self.coverage is None:
            result.pop('coverage', None)
        return result

    @model_validator(mode="after")
    def match_has_sufficient_confidence(self):
        if self.is_match and self.confidence < 0.7:
            raise ValueError("a visual pass requires confidence >= 0.7")
        if self.is_match is None and not self.issues:
            raise ValueError("an uncertain visual judgment must explain its limitation")
        return self


class VisualProviderProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=1, max_length=240)
    # Completion receipts retain the requested alias separately from the
    # provider's resolved model. Older persisted evidence predates this field.
    request_model: str | None = Field(default=None, min_length=1, max_length=240)
    provider_response_id: str | None = Field(default=None, max_length=500)
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    finish_reason: str | None = Field(default=None, max_length=120)
    usage: dict[str, Any] = Field(default_factory=dict)


class DurableVisualReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["durable-visual-report.v1"]
    outcome: Literal["passed", "failed", "indeterminate"]
    renders: tuple[VisualRenderEvidence, ...] = ()
    judgment: VisualJudgment | None = None
    issues: tuple[str, ...] = ()
    runtime_provenance: dict[str, Any] | None = None
    provider_provenance: VisualProviderProvenance | None = None

    @model_validator(mode="after")
    def outcome_matches_judgment(self):
        if self.outcome == "indeterminate":
            if not self.issues:
                raise ValueError("indeterminate visual evidence requires an issue")
            if self.judgment is not None and (
                self.judgment.is_match is not None or len(self.renders) != 4
                or self.provider_provenance is None
            ):
                raise ValueError("indeterminate provider evidence requires an uncertain judgment and provenance")
            return self
        if len(self.renders) != 4 or self.judgment is None:
            raise ValueError("visual pass/fail requires four renders and a judgment")
        if self.provider_provenance is None:
            raise ValueError("visual judgment requires provider provenance")
        if (self.outcome == "passed") != self.judgment.is_match:
            raise ValueError("visual outcome disagrees with judgment")
        return self

    def durable_evidence(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def brief_with_verified_geometry(brief, geometry_record, manifest_id):
    """Only same-manifest, same-contract measured facts may inform the vision gate."""
    result=dict(brief)
    result.pop('verified_geometry',None)
    result.pop('verified_artifacts', None)
    result.pop('manual_review_limits', None)
    if not geometry_record or not brief.get('acceptance'):
        return result
    if str(geometry_record['staging_manifest_id']) != str(manifest_id):
        raise ValueError('visual geometry evidence belongs to another candidate artifact')
    raw=dict(geometry_record['evidence']);raw.pop('runtime_provenance',None)
    report=DurableGeometryReport.model_validate(raw)
    contract=decode_acceptance(brief['acceptance'])
    if report.acceptance is None or report.acceptance.contract_sha256 != contract.digest():
        raise ValueError('visual geometry evidence belongs to another requirement contract')
    measured = acceptance_outcome(contract, report.acceptance.evidence)
    # Manual obligations remain open. The visual reviewer still needs the
    # independently measured geometry to identify visible contradictions.
    manual = (measured == 'indeterminate' and getattr(contract, 'manual_review_only', False)
              and brief.get('design_state') and geometry_preview_allowed(raw)
              and report.acceptance_contract.digest() == contract.digest()
              and all(r.outcome == 'passed' and r.details.get('measurement_binding', {}).get('status') == 'bound'
                      for r in report.acceptance.evidence))
    if manual:
        context = dict(base_revision_id=str(brief['design_state']['base_revision_id']),
                       checkpoint_manifest_id=str(manifest_id),
                       artifact_sha256s=[a.sha256 for a in report.artifacts if a.format == 'step'])
        checks = {c.check_id: c.model_dump(mode='json') for c in contract.checks}
        for row in report.acceptance.evidence:
            verify_binding_identity(row.details['measurement_binding'], check=checks[row.check_id],
                                    acceptance_digest=report.acceptance.contract_sha256, context=context,
                                    artifact_sha256s=context['artifact_sha256s'])
        result['manual_review_limits'] = list(contract.verification_limits)
    if manual or (report.outcome == 'passed' and measured == 'passed'):
        if brief.get('design_state'):
            # The same-manifest measurement lists files actually opened by the kernel.
            # Publication and byte-for-byte selection are checked again at the seal.
            result['verified_artifacts'] = [
                dict(format=f.format, sha256=f.sha256) for f in report.artifacts
            ]
        result['verified_geometry']={'evidence_id':str(geometry_record['id']),
            'staging_manifest_id':str(manifest_id),**report.acceptance.model_dump(mode='json')}
    return result


_SYSTEM_PROMPT = """You are a mechanical CAD visual validation system.
Compare the four orthographic/isometric renders with the supplied design brief.
Check overall form, proportions, requested holes/features, cavities, and disconnected
or floating bodies only when their connection is part of the requested design.
Independent native components may legitimately remain disconnected.
Judge visible design agreement. Exact millimeter dimensions, named property values,
solver validity, and whether files were exported belong to kernel/artifact checks;
do not infer them from unscaled pictures or mark a visual mismatch because pictures
lack dimensions or export evidence. A visual pass does not certify those facts.
Use the objective and confirmed inputs. Explicit revisions supersede only the affected requirements. Design-brief
assumptions are not additional requirements: never fail a model because it differs
from an unconfirmed assumption (for example, which side an unspecified bottom hole
opens onto). Report genuinely ambiguous requirements as uncertainty, without
inventing a preferred interpretation and treating it as an observed defect.
verified_geometry, when present, contains independently measured facts for these
exact rendered artifacts. Use only the scope and quantity each check actually
certifies. An occluded feature with matching certified measurements is not missing
merely because the image cannot reveal it. Check remaining visible form; do not
reinterpret a local wall probe as global thickness, or shaft diameter as mouth size.
Reject observable contradictions such as four requested visible corner holes being
replaced by one central hole. Never excuse a visible missing or extra feature.
If the requested visible feature cannot be assessed because views are occluded or
insufficient, return is_match:null and explain the uncertainty in issues. Do not
turn inability to observe a feature into either a confirmed mismatch or a pass.
Ignore cosmetic styling. Below 0.7 confidence return null. Do not use markdown.
Return a single JSON object with is_match (true, false, or null), confidence (0..1),
issues (string array), suggestions (string array) and any required coverage."""


_COVERAGE_PROMPT = """
Independently audit the ordered user inputs against the current active design, obligations,
same-artifact kernel results and rendered views. Look for omissions, local edits applied to
the wrong component, or stale dimensions. Compare measurements to the user's actual intent.
Keep manual_review_limits unverified. Report an observable contradiction as false and
otherwise return is_match:null while those obligations remain open.
Do not adopt historical values, assumptions or withdrawn conditions. Add a coverage JSON object
mapping EVERY design_state.active id to "passed", "failed" or "indeterminate". Use the matching
obligation ids in design_state.coverage to read the measured facts. For file obligations compare
the required formats against verified_artifacts, the files actually opened for this measurement.
Only check presence in this candidate. Publication is a later step. For numeric conditions use
verified_geometry with the corresponding obligation_id. A missing probe is not proof. Never infer exact dimensions
from pixels. If coverage is incomplete, uncertain, or the latest user intent and inspection
disagree, return is_match:null with issues. An observable contradiction must fail."""


class ReviewEvidenceError(ValueError):
    """Safe diagnostic code. Do not persist raw provider output as an error."""


def verify_visual_coverage(state, judgment):
    ids = {row['id'] for row in state['active']}
    coverage = judgment.coverage or {}
    if set(coverage) != ids or not ids:
        raise ReviewEvidenceError('incomplete_coverage')
    if judgment.is_match and any(value != 'passed' for value in coverage.values()):
        conflicts = sorted(f'{key}={status}' for key, status in coverage.items() if status != 'passed')
        raise ReviewEvidenceError('conflicting_coverage:' + ','.join(conflicts)[:480])
    if judgment.is_match and any(row['evidence'] == 'unverified' for row in state['obligations'].values()):
        raise ReviewEvidenceError('unverified_requirement')


class DurableVisualValidator:
    """Call only the vision provider; CAD rendering stays in the sandbox."""

    def __init__(
        self,
        *,
        client=None,
        code_generator=None,
        provenance_reader: Callable[[], dict[str, Any] | None] = (
            get_last_chat_completion_provenance
        ),
    ) -> None:
        self._client = client
        self._code_generator = code_generator
        self.provenance_reader = provenance_reader

    @property
    def client(self):
        if self._client is None:
            self._client = make_llm_client()
        return self._client

    async def judge(
        self,
        *,
        objective: str,
        design_brief: dict[str, Any],
        render_paths: tuple[Path, ...],
    ) -> tuple[VisualJudgment, dict[str, Any]]:
        if len(render_paths) != 4 or any(not path.is_file() for path in render_paths):
            raise ValueError("visual judgment requires four materialized renders")
        state = design_brief.get('design_state')
        if state:
            if not design_brief.get('verified_geometry'):
                raise ReviewEvidenceError('missing_geometry')
            design_brief = {**design_brief, 'design_state': {k: v for k, v in state.items() if k != 'retired'}}
        if contract := design_brief.get('acceptance'):
            objective = contract.get('objective') or objective
            design_brief = {k: v for k, v in design_brief.items() if v and k != 'acceptance'}
            if design_brief.get('verified_geometry'):
                facts = design_brief['verified_geometry']
                feedback = measurement_feedback(contract, facts)
                if state:
                    evidence = {row['check_id']: row for row in facts['evidence']}
                    for check, item in zip(contract['checks'], feedback, strict=True):
                        row = evidence[check['check_id']]
                        item['obligation_id'] = check['binding_ref']
                        item['measured'] = row['measured']
                        if check.get('pattern'):
                            item['observations'] = row.get('details', {}).get('observations', [])[:64]
                design_brief['verified_geometry'] = feedback
            else:
                design_brief['acceptance'] = {k: v for k, v in contract.items() if k != 'objective'}
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Objective: {objective}\n"
                    "Design brief: "
                    + json.dumps(design_brief, ensure_ascii=False, sort_keys=True)
                ),
            }
        ]
        for path in render_paths:
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{encoded}"},
                }
            )
        system = _SYSTEM_PROMPT
        if state:
            keys = [item['id'] for item in state['active']]
            schema = VisualJudgment.model_json_schema()
            schema['properties']['coverage'] = {
                'type': 'object', 'required': keys, 'additionalProperties': False,
                'properties': {key: {'enum': ['passed', 'failed', 'indeterminate']} for key in keys},
            }
            schema['required'].append('coverage')
            system += _COVERAGE_PROMPT + "\nReturn ONLY the JSON instance matching this schema. " \
                "Use scalar coverage values, keep explanations in issues.\n" + json.dumps(schema)
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        try:
            judgment, raw = await self._read_judgment(messages)
        except json.JSONDecodeError:
            if not state:
                raise
            # There is no parseable verdict. Use the one format retry with the
            # original views and checks, without forwarding untrusted output.
            judgment, _ = await self._read_judgment([*messages, {
                'role': 'user', 'content': 'The response was not valid JSON. Return a single valid JSON '
                'object with complete coverage for the same views. Keep any failures or uncertainty.'}])
            raw = None
        if state:
            if design_brief.get('manual_review_limits') and judgment.is_match is True:
                raise ReviewEvidenceError('unverified_requirement')
            try:
                verify_visual_coverage(state, judgment)
            except ReviewEvidenceError as exc:
                if raw is None or str(exc) != 'incomplete_coverage' or judgment.is_match is not True:
                    raise
                # A format retry cannot override an earlier negative or uncertain finding.
                if any(status != 'passed' for status in (judgment.coverage or {}).values()):
                    raise
                judgment, _ = await self._read_judgment([*messages,
                    {'role': 'assistant', 'content': raw},
                    {'role': 'user', 'content': 'Incomplete coverage keys. Return the complete JSON with a coverage '
                     'object keyed by ' + json.dumps(keys) + '. Check each item. Return null for any uncertainty.'}])
                verify_visual_coverage(state, judgment)
        if judgment.is_match is False and judgment.confidence < 0.7:
            judgment = VisualJudgment(is_match=None, confidence=judgment.confidence,
                                      issues=judgment.issues or ("视觉证据置信度不足",))
        provenance = self.provenance_reader()
        if provenance is None:
            raise RuntimeError("vision judgment completed without provenance")
        return judgment, provenance

    async def _read_judgment(self, messages):
        reset_chat_completion_provenance()
        response = await self.client.chat.completions.create(
            stream=True, model=settings.effective_vision_model, temperature=0.1,
            response_format={"type": "json_object"}, messages=messages,
        )
        choices = list(getattr(response, "choices", ()) or ())
        if not choices:
            raise ValueError("vision provider returned no choice")
        if getattr(choices[0], "finish_reason", None) == "length":
            raise ValueError("vision provider output was truncated")
        raw = str(choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1]
            if raw.endswith("```"):
                raw = raw[:-3].strip()
        try:
            return VisualJudgment.model_validate(json.loads(raw)), raw
        except ValidationError as exc:
            # Never persist generated values, arbitrary provider keys or raw messages.
            codes = set()
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                name = next(iter(error['loc']), 'judgment')
                field = name if name in VisualJudgment.model_fields else 'judgment'
                codes.add(f"{field}.{error['type']}")
            raise ReviewEvidenceError('invalid_response:' + ','.join(sorted(codes))) from exc

    async def report(
        self,
        *,
        objective: str,
        design_brief: dict[str, Any],
        render_paths: tuple[Path, ...],
        renders: tuple[VisualRenderEvidence, ...],
        runtime_provenance: dict[str, Any] | None,
    ) -> DurableVisualReport:
        """Return a strict tri-state report without disguising provider failure."""
        try:
            judgment, provenance = await self.judge(
                objective=objective,
                design_brief=design_brief,
                render_paths=render_paths,
            )
        except (asyncio.CancelledError, ProviderPaused):
            raise
        except ReviewEvidenceError as exc:
            return indeterminate_visual_report(
                issue=f"visual_evidence:{exc}", renders=renders, runtime_provenance=runtime_provenance)
        except Exception as exc:
            return indeterminate_visual_report(
                issue=f"vision_provider_unavailable:{type(exc).__name__}",
                renders=renders,
                runtime_provenance=runtime_provenance,
            )
        return DurableVisualReport(
            schema_version="durable-visual-report.v1",
            outcome="indeterminate" if judgment.is_match is None else "passed" if judgment.is_match else "failed",
            renders=renders,
            judgment=judgment,
            issues=judgment.issues,
            runtime_provenance=runtime_provenance,
            provider_provenance=provenance,
        )

    async def repair(
        self,
        *,
        source_code: str,
        issues: tuple[str, ...],
        suggestions: tuple[str, ...],
        design_context: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Apply the existing targeted visual-repair prompt with provenance."""
        reset_chat_completion_provenance()
        repaired = await self.repair_generator.fix_visual_issues(
            source_code,
            list(issues),
            list(suggestions),
            **({"design_context": design_context} if design_context else {}),
        )
        if not repaired.strip() or repaired.strip() == source_code.strip():
            raise ValueError("visual repair returned empty or unchanged source")
        provenance = self.provenance_reader()
        if provenance is None:
            raise RuntimeError("visual repair completed without provenance")
        return repaired, provenance

    @property
    def repair_generator(self):
        if self._code_generator is None:
            from app.agent.code_gen import CodeGenerator

            self._code_generator = CodeGenerator()
        return self._code_generator


def indeterminate_visual_report(
    *,
    issue: str,
    renders: tuple[VisualRenderEvidence, ...] = (),
    runtime_provenance: dict[str, Any] | None = None,
) -> DurableVisualReport:
    return DurableVisualReport(
        schema_version="durable-visual-report.v1",
        outcome="indeterminate",
        renders=renders,
        issues=(issue,),
        runtime_provenance=runtime_provenance,
    )
