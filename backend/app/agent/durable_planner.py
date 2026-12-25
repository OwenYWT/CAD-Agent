"""Planning-only adapter from the proven Agent planners to AgentPlan v1."""
from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from app.agent.assembly_planner import AssemblyPlan, AssemblyPlanner
from app.agent.design_brief import ensure_design_brief, apply_manufacturing_profile_to_brief
from app.agent.durable_plan import (
    AffectedObject,
    AgentPlan,
    AgentPlanStep,
    AgentValidationPolicy,
    ConfirmationPolicy,
    GateMode,
    ValidationGatePolicy,
)
from app.agent.multi_step import BuildPhase, BuildPlan, BuildStep, PlanDecomposer
from app.agent.planner import Planner
from app.domain.requirement_basis import (
    blocking_design_question, check_drawing_proposal, has_2d_output_intent, requested_features, stated_drawing_spans,
)
from app.models.schemas import CADPlan, DesignBrief, DesignQuestion, ModificationPlan, ManufacturingProfile
from app.validation.requirement_binding import extract_requirements


_CUBE_INTENT_MARKERS = (
    "cube",
    "cubic box",
    "\u6b63\u65b9\u4f53",
    "\u7acb\u65b9\u4f53",
)


def _has_explicit_cube_intent(objective: str) -> bool:
    lowered = objective.casefold()
    return any(marker in lowered for marker in _CUBE_INTENT_MARKERS)


def _cube_edge_from_acceptance(plan: CADPlan) -> float | None:
    acceptance = plan.design_brief.acceptance if plan.design_brief else None
    if acceptance is None:
        return None
    axis_values: dict[tuple[float, float, float], float] = {}
    intrinsic_edges: set[float] = set()
    for check in acceptance.checks:
        if (
            check.kind == "cube_edge"
            and check.comparison.op == "eq"
            and check.comparison.unit == "mm"
        ):
            intrinsic_edges.add(float(check.comparison.value))
            continue
        if check.kind != "overall_dimension" or check.comparison.op != "eq":
            continue
        axis = tuple(float(value) for value in check.scope.axis)
        if len(axis) != 3:
            continue
        axis_values[axis] = float(check.comparison.value)
    expected = [axis_values.get(axis) for axis in (
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 1.0),
    )]
    if intrinsic_edges:
        if len(intrinsic_edges) != 1:
            raise ValueError("cube acceptance contains conflicting edge dimensions")
        return intrinsic_edges.pop()
    if any(value is None for value in expected):
        return None
    if len({float(value) for value in expected}) != 1:
        raise ValueError("cube acceptance requires equal X, Y and Z dimensions")
    return float(expected[0])


def _cube_edge_from_dimensions(plan: CADPlan) -> float | None:
    dimensions = {str(key).lower(): float(value) for key, value in plan.dimensions.items()}
    axis_values = [dimensions.get(key) for key in ("length", "width", "height")]
    if all(value is not None for value in axis_values):
        if len({float(value) for value in axis_values}) != 1:
            raise ValueError("cube requirements require equal length, width and height")
        return float(axis_values[0])
    candidates = [dimensions.get("length"), dimensions.get("width"), dimensions.get("height")]
    if dimensions.get("diameter") is not None:
        candidates.append(dimensions["diameter"])
    if dimensions.get("radius") is not None:
        candidates.append(dimensions["radius"] * 2)
    candidates = [float(value) for value in candidates if value is not None]
    if not candidates or len(set(candidates)) != 1:
        return None
    return candidates[0]


def _cube_edge_from_objective(objective: str) -> float | None:
    """Recover an explicit cube edge when the model omits its CAD dimensions.

    The requirement extractor is deterministic and source-bound.  Only one
    positive exact edge value is accepted; missing, ranged, or conflicting
    values remain unavailable and are rejected by the normalizer.
    """
    extracted = extract_requirements(objective)
    if extracted.get("unsupported"):
        return None
    values = {
        float(row["comparison"]["value"])
        for row in extracted.get("requirements", ())
        if row.get("kind") == "cube_edge"
        and row.get("comparison", {}).get("op") == "eq"
        and row.get("comparison", {}).get("unit") == "mm"
    }
    if len(values) != 1:
        return None
    value = values.pop()
    return value if value > 0 else None


def _normalize_cube_requirements(
    plan: CADPlan,
    objective: str,
    *,
    source_objective: str | None = None,
) -> CADPlan:
    if (
        not _has_explicit_cube_intent(objective)
        or plan.part_type in {"box", "profile_2d", "assembly"}
    ):
        return plan
    edge = (
        _cube_edge_from_acceptance(plan)
        or _cube_edge_from_dimensions(plan)
        or _cube_edge_from_objective(source_objective or objective)
    )
    if edge is None or edge <= 0:
        raise ValueError("cube requirements do not contain one reliable edge dimension")
    canonical_feature = (
        f"base_box:length={edge:g},width={edge:g},height={edge:g}"
    )
    features = [
        canonical_feature,
        *[
            feature
            for feature in plan.features
            if "cylinder" not in feature.casefold()
        ],
    ]
    brief = ensure_design_brief(plan).model_copy(update={"artifact_type": "box"})
    return plan.model_copy(
        update={
            "part_type": "box",
            "dimensions": {
                "length": edge,
                "width": edge,
                "height": edge,
            },
            "features": features,
            "modeling_hint": "extrude_cut",
            "design_brief": brief,
        }
    )


def _normalize_generation_requirements(
    plan: CADPlan,
    objective: str,
    output_formats: tuple[str, ...],
    *,
    source_objective: str | None = None,
) -> CADPlan:
    if plan.part_type != "profile_2d":
        return plan
    if not set(output_formats) & {"step", "stl"}:
        return plan
    if set(output_formats) == {'step','stl'} and has_2d_output_intent(source_objective or objective):
        return plan
    dimensions = plan.dimensions
    if not {"length", "width", "height"}.issubset(dimensions):
        raise ValueError(
            "planner classified a solid-output request as profile_2d without length, width and height"
        )
    brief = ensure_design_brief(plan)
    solid_brief = brief.model_copy(update={"artifact_type": "box"})
    normalized = plan.model_copy(
        update={
            "part_type": "box",
            "modeling_hint": "extrude_cut",
            "design_brief": solid_brief,
        }
    )
    return _normalize_cube_requirements(
        normalized,
        objective,
        source_objective=source_objective,
    )



def _drawing_dimensions(plan: CADPlan, objective: str) -> DesignQuestion | None:
    """Freeze drawing extents in model mm. Named views share one DXF, with independent axes."""
    dims = plan.dimensions
    try:
        check_drawing_proposal(objective.splitlines(), dims)
    except ValueError:
        return DesignQuestion(question='方案中的图纸尺寸与已确认要求冲突，请明确要保留的尺寸。')
    objective = requested_features(objective)

    def value(*names):
        return next((dims[key] for name in names for key in (name, name + '_mm') if dims.get(key, 0) > 0), None)

    if '三视图' in objective or all(view in objective for view in ('俯视图', '正视图', '侧视图')):
        x, y, z = (value(name, name + '_mm', 'overall_' + name + '_mm', 'overall_' + name)
                   for name in ('length', 'width', 'height'))
        if not all((x, y, z)):
            return DesignQuestion(question='请补充三视图共用的长、宽、高及单位。')
        spans = {}
        for key, mm in dims.items():
            match = re.fullmatch(r'(.*?)(?:left|right|compartment_\d+)_length(?:_mm)?', key)
            if match:
                spans.setdefault(match[1], []).append(mm)
        for prefix, clearances in spans.items():
            if len(clearances) < 2:
                continue
            divider = value(prefix+'divider_thickness', 'divider_thickness', 'partition_thickness') or 0
            wall = value('wall_thickness','wall_thickness_mm') or 0
            required = sum(clearances) + (len(clearances)-1)*divider + 2*wall
            if required > x + 1e-6:
                return DesignQuestion(question=(
                    f'分区净长、隔板和侧壁合计 {required:g} mm，超过外长 {x:g} mm。'
                    '请明确保留外形还是净空，并说明侧壁、隔板及其他分区如何占位。'))
        dims.update(front_x=x, front_y=z, top_x=x, top_y=y, side_x=y, side_y=z)
    else:
        stated = stated_drawing_spans(objective)

        def use_span(label, *aliases):
            if label not in stated:
                return
            # Only add a missing canonical alias. Conflicts require a new proposal.
            dims.setdefault(aliases[0], stated[label])

        groups = re.findall(r'((?:[一二三四五六七八九\d]+层?\s*[、和与及,，]\s*)*[一二三四五六七八九\d]+)层平面图', objective)
        floors = [level for group in groups for level in re.findall(r'[一二三四五六七八九\d]+',group)]
        views = ['site'] if '总平面图' in objective else []
        for label in floors:
            if label in '一二三四五六七八九':
                label = str('一二三四五六七八九'.index(label) + 1)
            views.append('floor_' + label)
        if len(set(views)) > 1:
            if 'site' in views and '南北' in stated and '东西' in stated:
                use_span('东西', 'site_x', 'site_width', 'site_width_mm')
                use_span('南北', 'site_y', 'site_depth', 'site_depth_mm')
            for name in dict.fromkeys(views):
                for axis, alias in (('x', 'width'), ('y', 'depth')):
                    mm = value(f'{name}_{axis}', f'{name}_{alias}', f'{name}_{alias}_mm')
                    if mm is None:
                        return DesignQuestion(question=f'请明确 {name} 的面宽和进深，或说明可采用哪些概念尺寸。')
                    dims[f'{name}_{axis}'] = mm
        else:
            if '平面图' in objective or '户型图' in objective:
                use_span('面宽', 'envelope_width_mm', 'envelope_width', 'overall_width_mm', 'overall_width')
                use_span('进深', 'envelope_depth_mm', 'envelope_depth', 'overall_depth_mm', 'overall_depth')
            x = value('envelope_width_mm', 'overall_width_mm', 'overall_width', 'envelope_width')
            y = value('envelope_depth_mm', 'overall_depth_mm', 'overall_depth', 'envelope_depth')
            if x or y or '平面图' in objective or '户型图' in objective:
                x = x or value('x', 'length', 'length_mm', 'width')
                y = y or value('y', 'depth', 'depth_mm') or (value('width') if value('length','length_mm') else None)
                if not x or not y:
                    return DesignQuestion(question='请补充平面图的面宽和进深及单位，或说明可采用哪些概念尺寸。')
                dims.update(x=x, y=y)
            else:
                # Only bind the axes the user actually named. Unoriented profiles can rotate.
                axes = dict(re.findall(r'(?<![a-z])([xy])\s*(?:轴|方向)?\s*(长|宽)', objective.lower()))
                if set(axes.values()) == {'长', '宽'} and value('length') and value('width'):
                    for axis, name in axes.items():
                        dims.setdefault(axis, value('length' if name == '长' else 'width'))
    scales = re.findall(r'(?<!\d)1\s*[:：∶]\s*(\d+(?:\.\d+)?)', objective)
    if scales:
        dims['scale_denominator'] = float(scales[-1])
    units = re.findall(r'单位[为是用：: ]*(毫米|厘米|米|mm\b|cm\b|m\b)', objective)
    if units:
        dims['dimension_unit_mm'] = {'毫米':1,'mm':1,'厘米':10,'cm':10,'米':1000,'m':1000}[units[-1]]
    if plan.design_brief:
        for item in plan.design_brief.critical_dimensions:
            if item.name in dims and item.unit == "mm":
                item.value = dims[item.name]
    return None


def _drawing_formats(formats):
    # DXF is the measured geometry, including when the requested rendering is SVG.
    return ('dxf', 'svg') if 'svg' in formats else ('dxf',)


class DurableAgentPlanner:
    """Create an execution-free durable plan from existing planning assets."""

    def __init__(
        self,
        *,
        planner: Planner | None = None,
        decomposer: PlanDecomposer | None = None,
        assembly_planner: AssemblyPlanner | None = None,
    ) -> None:
        self.planner = planner or Planner()
        self.decomposer = decomposer or PlanDecomposer()
        self.assembly_planner = assembly_planner or AssemblyPlanner()

    @staticmethod
    def _is_simple(plan: CADPlan) -> bool:
        # DXF is one 2D document, not an incremental 3D feature tree. Feature
        # count must not send a profile through the FreeCAD solid backend.
        if plan.part_type == "profile_2d":
            return True
        return (
            plan.part_type not in {"custom", "organic", "assembly"}
            and len(plan.features) <= 2
            and len(plan.constraints) <= 2
        )

    @staticmethod
    def _confirmation(brief: DesignBrief) -> tuple[ConfirmationPolicy, str | None]:
        # Versioned requirements handle clarification through the explicit question tool.
        if brief.design_state is not None:
            return ConfirmationPolicy.NONE, None
        question = blocking_design_question(brief.open_questions)
        if not question:
            return ConfirmationPolicy.NONE, None
        return ConfirmationPolicy.REQUIRED, question

    @staticmethod
    def _strategy(plan: CADPlan) -> str:
        if plan.part_type == "profile_2d":
            return "profile_2d"
        if plan.part_type == "assembly":
            return "assembly_combine"
        if plan.modeling_hint.strip():
            return plan.modeling_hint.strip()
        return "parametric"

    async def plan_generation(
        self,
        objective: str,
        *,
        output_formats: tuple[str, ...] = ("step", "stl"),
    ) -> AgentPlan:
        plan = await self.requirements_generation(
            objective,
            output_formats=output_formats,
        )
        decomposition = await self.decompose_generation(plan)
        return self.compose_generation(
            objective,
            plan,
            decomposition=decomposition,
            output_formats=output_formats,
        )

    async def requirements_generation(
        self,
        objective: str,
        *,
        source_objective: str | None = None,
        output_formats: tuple[str, ...] = ("step", "stl"),
        require_acceptance: bool = False,
        acceptance_version=None,
        requirement_sources=None,
        manufacturing_profile=None,
        part_references=(),
    ) -> CADPlan | DesignQuestion:
        """Run only requirements interpretation; never generate CAD source."""
        profile = ManufacturingProfile.model_validate(manufacturing_profile) if manufacturing_profile is not None else None
        # Preferences are context, not additional geometry source assertions.
        messages = ([{"role": "user", "content": profile.prompt_context()}] if profile else [])
        if part_references:
            messages.append({"role": "user", "content": "目录参考资料，仅供设计参考，具体配合以用户确认为准。\n" + json.dumps(part_references, ensure_ascii=False)})
        messages.append({"role": "user", "content": objective})
        result = await self.planner.plan_new(
            messages,
            **({"require_acceptance": True} if require_acceptance else {}),
            **({'acceptance_version': acceptance_version} if acceptance_version else {}),
            **({'requirement_sources': requirement_sources} if requirement_sources is not None else {}),
        )
        if isinstance(result, DesignQuestion):
            return result
        if require_acceptance and result.part_type != 'profile_2d':
            if result.design_brief is None or result.design_brief.acceptance is None:
                raise ValueError('new solid requirements must retain their acceptance contract')
            if result.design_brief.acceptance.objective != objective:
                raise ValueError('acceptance contract objective differs from the submitted requirement')
        source_objective = source_objective or next(
            (
                str(source.get("text"))
                for source in requirement_sources or ()
                if source.get("source_input_id") == "objective"
                and source.get("source_kind") == "user"
                and source.get("text")
            ),
            None,
        )
        # V2 accepts a validated, source-bound proposal. A primitive keyword
        # cannot authorize changing its topology or discarding its features.
        if require_acceptance and acceptance_version == 'engineering-acceptance.v2':
            normalized = result
        else:
            normalized = _normalize_generation_requirements(
                result, objective, output_formats, source_objective=source_objective)
            normalized = _normalize_cube_requirements(
                normalized, objective, source_objective=source_objective)
        if normalized.part_type == 'profile_2d':
            supplements = [row['text'] for row in requirement_sources or () if row['source_kind']=='confirmed']
            ensure_design_brief(normalized).confirmed_inputs = supplements
            question = _drawing_dimensions(normalized, '\n'.join([source_objective or objective, *supplements]))
            if question:
                return question
        if profile is not None:
            normalized.manufacturing_profile = profile
            apply_manufacturing_profile_to_brief(ensure_design_brief(normalized), profile)
        return normalized

    async def decompose_generation(
        self,
        plan: CADPlan,
    ) -> dict[str, Any] | None:
        """Return a JSON-safe decomposition for plans that need another call."""
        if plan.part_type == "assembly":
            assembly = await self.assembly_planner.plan_assembly(
                plan,
                allow_fallback=False,
            )
            return {
                "kind": "assembly",
                "assembly": assembly.model_dump(mode="json"),
            }
        if self._is_simple(plan):
            return None
        build = await self.decomposer.decompose(
            plan,
            allow_fallback=False,
        )
        return {
            "kind": "build",
            "complexity": build.complexity,
            "steps": [
                {
                    "phase": step.phase.value,
                    "description": step.description,
                }
                for step in build.steps
            ],
        }

    def compose_generation(
        self,
        objective: str,
        plan: CADPlan,
        *,
        decomposition: dict[str, Any] | None,
        output_formats: tuple[str, ...] = ("step", "stl"),
    ) -> AgentPlan:
        """Map persisted requirements/decomposition into the strict plan."""
        brief = ensure_design_brief(plan)
        confirmation, reason = self._confirmation(brief)

        if plan.part_type == "assembly":
            if not decomposition or decomposition.get("kind") != "assembly":
                raise ValueError("assembly plan requires assembly decomposition")
            return self._assembly_plan(
                objective,
                plan,
                brief,
                confirmation,
                reason,
                output_formats,
                AssemblyPlan.model_validate(decomposition["assembly"]),
            )

        affected = (
            AffectedObject(
                object_id="part-main",
                object_type=(
                    "profile" if plan.part_type == "profile_2d" else "part"
                ),
                # The display label has a shorter wire limit than the source
                # brief. Keep the complete objective/brief/criteria below.
                label=(brief.intent_summary or plan.description)[:240],
                change="create",
            ),
        )
        formats = (
            _drawing_formats(output_formats)
            if plan.part_type == "profile_2d"
            else tuple(output_formats)
        )
        if self._is_simple(plan):
            if decomposition is not None:
                raise ValueError("simple plan cannot include decomposition")
            steps = (
                AgentPlanStep(
                    step_key="model-main",
                    kind="model",
                    description=plan.description,
                    affected_object_ids=("part-main",),
                    output_formats=formats,
                ),
            )
            model_kind = (
                "profile_2d"
                if plan.part_type == "profile_2d"
                else "simple"
            )
        else:
            if not decomposition or decomposition.get("kind") != "build":
                raise ValueError("complex plan requires build decomposition")
            build = BuildPlan(
                complexity=str(decomposition.get("complexity") or "complex"),
                steps=[
                    BuildStep(
                        phase=BuildPhase(str(step["phase"])),
                        description=str(step["description"]),
                    )
                    for step in decomposition.get("steps") or []
                ],
            )
            if not build.steps:
                raise ValueError("build decomposition cannot be empty")
            mapped: list[AgentPlanStep] = []
            previous: str | None = None
            for index, step in enumerate(build.steps, start=1):
                key = f"model-{index:02d}-{step.phase.value}"
                mapped.append(
                    AgentPlanStep(
                        step_key=key,
                        kind="model",
                        description=step.description,
                        depends_on=(previous,) if previous else (),
                        affected_object_ids=("part-main",),
                        output_formats=(
                            formats if index == len(build.steps) else ()
                        ),
                    )
                )
                previous = key
            steps = tuple(mapped)
            model_kind = "complex"

        return AgentPlan(
            objective=objective,
            operation="generate",
            model_kind=model_kind,
            modeling_strategy=self._strategy(plan),
            design_brief=brief,
            affected_objects=affected,
            steps=steps,
            confirmation_policy=confirmation,
            confirmation_reason=reason,
        )

    def compose_freecad_generation(
        self,
        objective: str,
        plan: CADPlan,
        *,
        output_formats: tuple[str, ...] = ("step", "stl"),
    ) -> AgentPlan:
        """Compose one atomic FreeCAD step from the complete typed requirements."""
        if plan.part_type == "profile_2d":
            raise ValueError("2D profiles require the DXF generation path")
        assembly = plan.part_type == "assembly"
        brief = ensure_design_brief(plan)
        confirmation, reason = self._confirmation(brief)
        return AgentPlan(
            objective=objective,
            operation="generate",
            model_kind="assembly" if assembly else "simple",
            modeling_strategy="freecad_operations",
            design_brief=brief,
            affected_objects=(
                AffectedObject(
                    object_id="part-main",
                    object_type="assembly" if assembly else "part",
                    label=(brief.intent_summary or plan.description)[:240],
                    change="create",
                ),
            ),
            steps=(
                AgentPlanStep(
                    step_key="model-main",
                    kind="model",
                    description=plan.description,
                    affected_object_ids=("part-main",),
                    output_formats=tuple(output_formats),
                ),
            ),
            confirmation_policy=confirmation,
            confirmation_reason=reason,
        )

    def _assembly_plan(
        self,
        objective: str,
        plan: CADPlan,
        brief: DesignBrief,
        confirmation: ConfirmationPolicy,
        reason: str | None,
        output_formats: tuple[str, ...],
        assembly: AssemblyPlan,
    ) -> AgentPlan:
        objects: list[AffectedObject] = []
        steps: list[AgentPlanStep] = []
        part_keys: list[str] = []
        for index, part in enumerate(assembly.parts, start=1):
            key = f"part-{index:02d}"
            part_keys.append(key)
            objects.append(
                AffectedObject(
                    object_id=key,
                    object_type="part",
                    label=part.name[:240],
                    change="create",
                )
            )
            steps.append(
                AgentPlanStep(
                    step_key=key,
                    kind="assembly_part",
                    description=part.description,
                    affected_object_ids=(key,),
                    part_name=part.name,
                    part_dimensions=dict(part.dimensions),
                    part_position=tuple(part.position),
                    part_color=part.color,
                )
            )
        steps.append(
            AgentPlanStep(
                step_key="combine",
                kind="assembly_combine",
                description=assembly.assembly_description,
                depends_on=tuple(part_keys),
                affected_object_ids=tuple(part_keys),
                output_formats=tuple(output_formats),
            )
        )
        return AgentPlan(
            objective=objective,
            operation="generate",
            model_kind="assembly",
            modeling_strategy="assembly_combine",
            design_brief=brief,
            affected_objects=tuple(objects),
            steps=tuple(steps),
            confirmation_policy=confirmation,
            confirmation_reason=reason,
            validation_policy=AgentValidationPolicy(
                bom=ValidationGatePolicy(
                    mode=GateMode.REQUIRED,
                    repair_budget=0,
                ),
            ),
        )

    async def plan_modification(
        self,
        existing_code: str,
        objective: str,
        *,
        expected_base_revision_id: UUID,
        output_formats: tuple[str, ...] = ("step", "stl"),
    ) -> AgentPlan:
        modification = await self.requirements_modification(
            existing_code,
            objective,
        )
        return self.compose_modification(
            objective,
            modification,
            expected_base_revision_id=expected_base_revision_id,
            output_formats=output_formats,
        )

    async def requirements_modification(
        self,
        existing_code: str,
        objective: str,
        *, require_acceptance: bool = False, acceptance_version=None, verified_state=None, requirement_sources=None,
        manufacturing_profile=None, part_references=(),
    ) -> ModificationPlan | DesignQuestion:
        """Interpret a modification without generating or executing source."""
        profile = ManufacturingProfile.model_validate(manufacturing_profile) if manufacturing_profile is not None else None
        messages = ([{"role": "user", "content": profile.prompt_context()}] if profile else [])
        if part_references:
            messages.append({"role": "user", "content": "目录参考资料，仅供设计参考，具体配合以用户确认为准。\n" + json.dumps(part_references, ensure_ascii=False)})
        messages.append({"role": "user", "content": objective})
        result = await self.planner.plan_modification(
            messages,
            existing_code,
            **({'require_acceptance':True} if require_acceptance else {}),
            **({'acceptance_version': acceptance_version} if acceptance_version else {}),
            **({'verified_state': verified_state} if verified_state is not None else {}),
            **({'requirement_sources': requirement_sources} if requirement_sources is not None else {}),
        )
        if isinstance(result, DesignQuestion):
            return result
        if require_acceptance and (result.acceptance is None or result.acceptance.objective != objective):
            raise ValueError('modification must retain its submitted acceptance contract')
        if not result.acceptance:
            result.confirmed_inputs = [row['text'] for row in requirement_sources or () if row['source_kind'] == 'confirmed']
        return result

    def compose_modification(
        self,
        objective: str,
        modification: ModificationPlan,
        *,
        expected_base_revision_id: UUID,
        output_formats: tuple[str, ...] = ("step", "stl"),
    ) -> AgentPlan:
        drawing = bool(output_formats) and set(output_formats) <= {'dxf', 'svg'}
        choices = modification.design_choices if modification.design_state else None
        brief = DesignBrief(
            intent_summary=modification.description,
            artifact_type="profile_2d" if drawing else "custom",
            manufacturing_posture="二维图纸" if drawing else "工艺未指定" if modification.design_state else "printable",
            assumptions=list(choices.assumptions) if choices else [],
            functional_requirements=[r.condition for r in modification.design_state.active] if modification.design_state else [
                *modification.new_features,
                *(
                    f"{name}={value:g} mm"
                    for name, value in modification.target_params.items()
                ),
            ],
            acceptance_criteria=([item.condition for item in modification.design_state.obligations.values()]
                                 if modification.design_state else ["修改后代码可执行并导出请求的工程文件"]),
            design_state=modification.design_state,
            acceptance=modification.acceptance,
            confirmed_inputs=modification.confirmed_inputs,
            part_references=modification.part_references,
            open_questions=['必须确认：'+item for item in modification.acceptance.unresolved] if modification.acceptance else [],
        )
        if modification.design_state:
            apply_manufacturing_profile_to_brief(brief, modification.manufacturing_profile)
        return AgentPlan(
            objective=objective,
            operation="modify",
            model_kind="profile_2d" if drawing and modification.design_state else "simple",
            modeling_strategy=modification.modification_type,
            design_brief=brief,
            expected_base_revision_id=expected_base_revision_id,
            affected_objects=(
                AffectedObject(
                    object_id="part-main",
                    object_type="part",
                    label="当前模型",
                    change="modify",
                ),
            ),
            steps=(
                AgentPlanStep(
                    step_key="modify-main",
                    kind="modify",
                    description=modification.description,
                    affected_object_ids=("part-main",),
                    output_formats=_drawing_formats(output_formats) if drawing else tuple(output_formats),
                ),
            ),
            confirmation_policy=ConfirmationPolicy.REQUIRED,
            confirmation_reason="修改现有工程版本前需要确认计划。",
        )
