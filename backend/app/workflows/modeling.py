"""Source-only adapter for durable Agent modeling steps."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from app.agent.code_gen import CodeGenerator
from app.agent.durable_plan import AgentPlan, AgentPlanStep
from app.geometry_ir.planner import render_geometry_plan, summarize_geometry_plan
from app.config import settings
from app.examples.retriever import ExampleRetriever
from app.llm import (
    get_last_chat_completion_provenance,
    reset_chat_completion_provenance,
)
from app.models.schemas import CADPlan, ModificationPlan, ManufacturingProfile


class Retriever(Protocol):
    async def find_similar(
        self,
        query: str,
        top_k: int = 3,
        **kwargs,
    ) -> list[dict]: ...


@dataclass(frozen=True, slots=True)
class SourceGenerationResult:
    source_code: str
    mode: str
    generator_kind: str
    provenance: dict[str, Any]


def _default_retriever() -> Retriever:
    if settings.example_retriever.strip().lower() == "vector":
        from app.examples.vector_retriever import VectorExampleRetriever

        return VectorExampleRetriever()
    return ExampleRetriever()


class DurableModelingSourceGenerator:
    """Use proven retrieval/codegen components without owning execution state."""

    def __init__(
        self,
        *,
        retriever: Retriever | None = None,
        code_generator: CodeGenerator | None = None,
        provenance_reader: Callable[[], dict[str, Any] | None] = (
            get_last_chat_completion_provenance
        ),
    ) -> None:
        self.retriever = retriever or _default_retriever()
        self.code_generator = code_generator or CodeGenerator()
        self.provenance_reader = provenance_reader

    async def generate_step_source(
        self,
        *,
        plan: AgentPlan,
        step: AgentPlanStep,
        requirements: dict[str, Any],
        previous_source: str | None,
        step_index: int,
    ) -> SourceGenerationResult:
        profile = (ManufacturingProfile.model_validate(requirements['manufacturing_profile'])
                   if requirements.get('manufacturing_profile') is not None else None)
        objective = plan.design_brief.acceptance.objective if plan.design_brief.acceptance else plan.objective
        if state := plan.design_brief.design_state:
            objective = json.dumps([row.model_dump(exclude={'quote', 'source_id'}) for row in state.active],
                                   ensure_ascii=False)
        if plan.model_kind == "assembly":
            return await self._generate_assembly_source(
                step=step,
                objective=objective,
                part_sources=tuple(requirements.get("part_sources") or ()),
                manufacturing_profile=profile,
            )
        reset_chat_completion_provenance()
        if plan.operation == "modify":
            if step.kind != "modify" or step_index != 0:
                raise ValueError("modification plan must contain one modify step")
            existing_code = str(requirements.get("existing_code") or "")
            modification = ModificationPlan.model_validate(
                requirements["modification_plan"]
            )
            examples = await self.retriever.find_similar(objective if plan.design_brief.design_state else plan.objective, top_k=2)
            source = await self.code_generator.modify(
                modification,
                existing_code,
                examples,
                [{"role": "user", "content": plan.objective}],
                mode=self._mode(step),
                **({'manufacturing_profile': profile} if profile is not None else {}),
            )
            return self._result(source, step, "modify")

        cad_plan = CADPlan.model_validate(requirements)
        if plan.model_kind == "complex":
            accumulated = previous_source or "import cadquery as cq\nimport math\n\n"
            snippet = await self.code_generator.generate_step(
                step.description,
                accumulated,
                step_index,
                len(plan.steps),
                plan_context=objective + "\n" + self._plan_context(cad_plan),
            )
            return self._result(
                self._merge_step_source(accumulated, snippet),
                step,
                "generate_step",
            )

        if step_index != 0 or previous_source is not None:
            raise ValueError("simple/profile plan must generate exactly one source")
        examples = await self.retriever.find_similar(
            cad_plan.description,
            top_k=3,
            part_type=cad_plan.part_type,
            features=cad_plan.features,
            modeling_hint=cad_plan.modeling_hint or None,
        )
        if plan.model_kind == "profile_2d":
            source = await self.code_generator.generate_2d(
                cad_plan,
                examples,
                [{"role": "user", "content": plan.objective}],
            )
        else:
            source = await self.code_generator.generate(
                cad_plan,
                examples,
                [{"role": "user", "content": plan.objective}],
            )
        return self._result(
            source,
            step,
            "generate_2d" if plan.model_kind == "profile_2d" else "generate",
        )

    async def _generate_assembly_source(
        self,
        *,
        step: AgentPlanStep,
        objective: str,
        part_sources: tuple[dict[str, Any], ...],
        manufacturing_profile: ManufacturingProfile | None = None,
    ) -> SourceGenerationResult:
        reset_chat_completion_provenance()
        if step.kind == "assembly_part":
            function_name = step.step_key.replace("-", "_")
            source = await self.code_generator.generate_single_part(
                function_name,
                f"{step.description}\n装配需求（仅实现分配给当前零件的部分）: {objective}",
                step.part_dimensions,
                await self.retriever.find_similar(step.description, top_k=2),
                **({'manufacturing_profile': manufacturing_profile} if manufacturing_profile is not None else {}),
            )
            return self._result(source, step, "generate_single_part")
        if step.kind != "assembly_combine":
            raise ValueError("unsupported assembly modeling step")
        if not part_sources or len(part_sources) != len(step.depends_on):
            raise ValueError("assembly combine requires every planned part source")
        source_by_key = {str(item["step_key"]): item for item in part_sources}
        if set(source_by_key) != set(step.depends_on):
            raise ValueError("assembly combine source set does not match dependencies")
        part_codes = [
            {
                "name": str(source_by_key[key]["function_name"]),
                "label": str(source_by_key[key]["part_name"]),
                "code": str(source_by_key[key]["source_code"]),
                "position": list(source_by_key[key]["position"]),
                "color": str(source_by_key[key]["color"]),
            }
            for key in step.depends_on
        ]
        source = await self.code_generator.generate_assembly_combiner(part_codes)
        provenance = self.provenance_reader()
        if provenance is None:
            request_bytes = json.dumps(
                part_codes,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            provenance = {
                "provider": "internal",
                "model": "assembly-combiner.v1",
                "provider_response_id": None,
                "request_hash": hashlib.sha256(request_bytes).hexdigest(),
                "response_hash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "finish_reason": "deterministic",
                "usage": {},
            }
        return self._result(
            source,
            step,
            "generate_assembly_combiner",
            provenance=provenance,
        )

    def _result(
        self,
        source: str,
        step: AgentPlanStep,
        generator_kind: str,
        *,
        provenance: dict[str, Any] | None = None,
    ) -> SourceGenerationResult:
        if not source.strip():
            raise ValueError("code generator returned empty source")
        provenance = provenance or self.provenance_reader()
        if provenance is None:
            raise RuntimeError(
                "code generation completed without provider provenance"
            )
        return SourceGenerationResult(
            source_code=source,
            mode=self._mode(step),
            generator_kind=generator_kind,
            provenance=provenance,
        )

    @staticmethod
    def _mode(step: AgentPlanStep) -> str:
        return (
            "2d"
            if step.output_formats
            and set(step.output_formats).issubset({"dxf", "svg"})
            else "3d"
        )

    @staticmethod
    def _plan_context(plan: CADPlan) -> str:
        return (
            f"{summarize_geometry_plan(plan)}\n\n"
            f"{render_geometry_plan(plan)}"
            + ('\n' + plan.manufacturing_profile.prompt_context() if plan.manufacturing_profile else '')
        )

    @staticmethod
    def _merge_step_source(accumulated: str, snippet: str) -> str:
        clean_lines = []
        for line in snippet.strip().splitlines():
            stripped = line.strip()
            if stripped.startswith("show_object"):
                continue
            if stripped.startswith("import ") or stripped.startswith("from "):
                continue
            clean_lines.append(line)
        clean = "\n".join(clean_lines).strip()
        if not clean:
            raise ValueError("code generator returned an empty modeling step")
        return accumulated.rstrip() + "\n\n" + clean + "\n"
