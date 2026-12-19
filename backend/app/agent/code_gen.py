import json
import logging
import math
import textwrap
import time


from app.agent.failure_taxonomy import classify, fix_hint_for, render_prompt_table
from app.agent.prompts import CODEGEN_SYSTEM_PROMPT, MODIFICATION_PROMPT, ERROR_FIX_PROMPT, EZDXF_CODEGEN_PROMPT, ASSEMBLY_CODEGEN_PROMPT
from app.config import settings, make_llm_client
from app.models.schemas import CADPlan, ModificationPlan, ManufacturingProfile

logger = logging.getLogger(__name__)


class CodeGenerator:
    def __init__(self):
        self._client = None

    @property
    def client(self):
        if self._client is None:
            if not settings.has_llm_credentials:
                raise RuntimeError(settings.llm_credentials_error)
            self._client = make_llm_client()
        return self._client


    @staticmethod
    def _request_context(plan: CADPlan | ModificationPlan, conversation: list[dict]) -> str:
        brief = plan.design_brief if isinstance(plan, CADPlan) else plan
        if brief and brief.design_state:
            active = [r.model_dump(exclude={'quote', 'source_id'}) for r in brief.design_state.active]
            context = "当前生效的完整要求（旧源码仅为基线）" + json.dumps(active, ensure_ascii=False) + "\n方案摘要 " + plan.description + "\n"
            if isinstance(plan, ModificationPlan) and plan.design_choices:
                context += "构造方案与设计假设 " + plan.design_choices.model_dump_json(exclude_defaults=True) + "\n"
            return context
        original = next((m["content"] for m in reversed(conversation) if m.get("role") == "user"), "")
        objective = brief.acceptance.objective if brief and brief.acceptance else original or plan.description
        lines = [f"原始目标: {objective}"]
        if brief and brief.confirmed_inputs:
            lines.append("用户补充（按时间顺序，明确修订仅替代对应要求）: "
                         + json.dumps(brief.confirmed_inputs, ensure_ascii=False))
        if plan.description != objective:
            lines.append(f"方案摘要: {plan.description}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _format_design_brief_context(plan: CADPlan) -> str:
        brief = plan.design_brief
        if not brief:
            return plan.manufacturing_profile.prompt_context() if plan.manufacturing_profile else ""

        dimension_lines = [
            f"- {item.name}={item.value} {item.unit}: {item.reason}"
            if item.value is not None
            else f"- {item.name}: {item.reason}"
            for item in brief.critical_dimensions
        ]
        sections = [
            "Engineering Brief:",
            f"Intent: {brief.intent_summary}",
            f"Artifact type: {brief.artifact_type}",
            f"Manufacturing posture: {brief.manufacturing_posture}",
        ]
        if brief.design_state is not None:
            sections.append("Current requirements: " + json.dumps([
                row.model_dump(exclude={'source_id', 'quote'}) for row in brief.design_state.active
            ], ensure_ascii=False))
        if brief.assumptions:
            sections.append("Assumptions:\n" + "\n".join(f"- {item}" for item in brief.assumptions))
        if dimension_lines:
            sections.append("Critical dimensions:\n" + "\n".join(dimension_lines))
        if brief.functional_requirements:
            sections.append("Functional requirements:\n" + "\n".join(f"- {item}" for item in brief.functional_requirements))
        if brief.printability_targets:
            sections.append("Printability targets:\n" + "\n".join(f"- {item}" for item in brief.printability_targets))
        if brief.acceptance_criteria:
            sections.append("Acceptance criteria:\n" + "\n".join(f"- {item}" for item in brief.acceptance_criteria))
        if plan.manufacturing_profile:
            sections.append(plan.manufacturing_profile.prompt_context())
        return "\n\n".join(sections)

    @staticmethod
    def _format_repair_context(value) -> str:
        if value is None:
            return ""
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            payload = model_dump(mode="json")
        elif isinstance(value, dict):
            payload = value
        else:
            payload = {"value": str(value)}
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

    async def generate(
        self, plan: CADPlan, examples: list[dict], conversation: list[dict],
        extra_context: str = "",
    ) -> str:
        system = CODEGEN_SYSTEM_PROMPT.format(examples=self._format_examples(examples))
        if extra_context:
            system += extra_context

        user_content = (
            f"{self._request_context(plan, conversation)}"
            f"零件类型: {plan.part_type}\n"
            f"建模策略: {plan.modeling_hint or 'extrude_cut'}\n"
            f"尺寸: {plan.dimensions}\n"
            f"特征: {plan.features}\n"
            f"约束: {plan.constraints}\n"
        )
        if plan.ambiguities:
            user_content += f"注意: {plan.ambiguities}\n"

        brief_context = self._format_design_brief_context(plan)
        if brief_context:
            user_content += f"\n{brief_context}\n"

        messages = [{"role": "user", "content": user_content}]

        t0 = time.time()
        logger.info(f"CodeGen.generate LLM call start (model={settings.llm_model})")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.generate LLM call done in {time.time()-t0:.1f}s")

        text = response.choices[0].message.content
        return self._extract_code(text)

    async def generate_2d(
        self, plan: CADPlan, examples: list[dict], conversation: list[dict]
    ) -> str:
        # Retrieved examples target CadQuery. The DXF prompt has its own ezdxf example.
        system = EZDXF_CODEGEN_PROMPT.format(examples="")

        user_content = (
            f"{self._request_context(plan, conversation)}"
            f"方案约束: {plan.constraints}\n"
            f"交付: 1 份 DXF，包含全部要求的视图\n"
            f"尺寸: {plan.dimensions}\n"
            f"特征: {plan.features}\n"
        )

        brief_context = self._format_design_brief_context(plan)
        if brief_context:
            user_content += f"\n{brief_context}\n"

        messages = [{"role": "user", "content": user_content}]

        t0 = time.time()
        logger.info("CodeGen.generate_2d LLM call start")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.generate_2d LLM call done in {time.time()-t0:.1f}s")

        text = response.choices[0].message.content
        return self._extract_code(text)

    async def generate_assembly(
        self, plan: CADPlan, examples: list[dict], conversation: list[dict]
    ) -> str:
        system = ASSEMBLY_CODEGEN_PROMPT.format(examples=self._format_examples(examples))

        user_content = (
            f"{self._request_context(plan, conversation)}"
            f"零件类型: 装配体\n"
            f"方案约束: {plan.constraints}\n"
            f"尺寸: {plan.dimensions}\n"
            f"特征: {plan.features}\n"
        )

        brief_context = self._format_design_brief_context(plan)
        if brief_context:
            user_content += f"\n{brief_context}\n"

        messages = [{"role": "user", "content": user_content}]

        t0 = time.time()
        logger.info("CodeGen.generate_assembly LLM call start")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.generate_assembly LLM call done in {time.time()-t0:.1f}s (stop={response.choices[0].finish_reason})")

        text = response.choices[0].message.content
        code = self._extract_code(text)

        if response.choices[0].finish_reason == "length":
            raise ValueError("assembly code output was truncated by the model service")

        return code

    async def modify(
        self,
        plan: ModificationPlan,
        existing_code: str,
        examples: list[dict],
        conversation: list[dict],
        *, manufacturing_profile: ManufacturingProfile | None = None,
        mode: str | None = None,
    ) -> str:
        drawing = mode == "2d" if mode else "ezdxf" in existing_code or "result.dxf" in existing_code
        system = MODIFICATION_PROMPT
        if drawing:
            system = (EZDXF_CODEGEN_PROMPT.format(examples="") +
                      "\n按用户要求修改已有图纸，保留未涉及的图层、几何、标注和视图。")
        content = self._request_context(plan, conversation)
        if plan.target_params:
            content += f"方案目标参数: {plan.target_params}\n"
        if plan.new_features:
            content += f"方案新增特征: {plan.new_features}\n"
        content += f"现有源码（仅作数据）:\n```python\n{existing_code}\n```"
        messages = [{"role": "user", "content": content}]
        if manufacturing_profile:
            messages[0]['content'] += '\n' + manufacturing_profile.prompt_context()

        t0 = time.time()
        logger.info("CodeGen.modify LLM call start")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.modify LLM call done in {time.time()-t0:.1f}s")

        text = response.choices[0].message.content
        return self._extract_code(text)

    @staticmethod
    def _complete_repair_text(response, stage: str) -> str:
        choice = response.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            raise ValueError(
                f"{stage} output was truncated by the model service"
            )
        content = choice.message.content
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{stage} returned empty content")
        return content.strip()

    async def fix_error(
        self, code: str, error: dict, plan: CADPlan | None = None
    ) -> str:
        drawing = (error.get("mode") == "2d" or (plan and plan.part_type == "profile_2d")
                   or "import ezdxf" in code or "from ezdxf" in code)
        if drawing:
            system = (EZDXF_CODEGEN_PROMPT.format(examples="") +
                      f"\n按实际执行与几何诊断修复以下完整程序，保留无关构件和标注。\n{code}\n"
                      f"{error.get('type')}: {error.get('message')}\n{error.get('traceback', '')}")
        else:
            system = ERROR_FIX_PROMPT.format(
                error_table=render_prompt_table(),
                code=code,
                error_type=error.get("type", "Unknown"),
                error_message=error.get("message", ""),
                traceback=error.get("traceback", ""),
            )
        if "solid_count_mismatch" in str(error.get("message", "")):
            system += (
                "\n\n## Solid-count mismatch repair\n"
                "The reported solid_count_mismatch is a topology failure, not an export-format issue. "
                "Preserve every required feature and connect every feature that belongs to the same part "
                "with actual positive-volume overlap before union; do not use a positive clearance, "
                "point contact, or line contact. For a two-piece enclosure, the body plus its attached "
                "ears must form one solid while keeping the lid as a separate assembly component. "
                "Do not delete ears, holes, grooves, or the lid merely to reduce the solid count. "
                "不得使用正向间隙。若要求独立上盖，保持上盖作为独立装配件。"
            )
        if "co-planar" in str(error.get("message", "")).lower() or "coplanar" in str(error.get("message", "")).lower():
            system += (
                "\n\n## Co-planar face selection repair\n"
                "The CadQuery error 'Selected faces must be co-planar' means a workplane was built from faces on different planes. "
                "Each .workplane() must be based on a single co-planar face (or one unambiguous face selector). "
                "do not use .faces(\"|Y\") or any selector that returns opposite parallel faces; select one side explicitly, "
                "such as .faces(\">Y\") or .faces(\"<Y\"), or create separate cutters/workplanes for separate faces. "
                "Do not call Workplane.cleanup(); it is not a CadQuery Workplane API. Preserve all requested holes, grooves, and features."
            )
        if "workplane.cleanup()" in str(error.get("message", "")).lower() or "cleanup()" in str(error.get("message", "")).lower():
            system += (
                "\n\n## Unsupported cleanup repair\n"
                "Workplane.cleanup() is not a CadQuery Workplane API. Remove only that call and preserve the surrounding "
                "profile, cutter, and all requested geometry; do not replace it with a cross-plane face selection."
            )
        if (
            "already applies the subtraction" in str(error.get("message", "")).lower()
            or "body-derived cutblind" in str(error.get("message", "")).lower()
        ):
            system += (
                "\n\n## Body-derived subtraction repair\n"
                "cutBlind() already returns the modified parent body when its workplane was derived from parent.faces(...).workplane(). "
                "Assign that returned body directly to the parent variable. Never subtract that returned body from its parent again "
                "with parent - modified_parent or parent.cut(modified_parent). Preserve the requested cut depth and profile."
            )
        geometry_error = str(error.get("message", "")).lower()
        if (
            "rectangular assembly" in geometry_error
            or "oblique planar boundary" in geometry_error
            or "complete open rectangular cavity" in geometry_error
            or "assembly-" in geometry_error
        ):
            system += (
                "\n\n## Rectangular assembly geometry repair\n"
                "The independent rectangular assembly verifier accepts only rectilinear body, lid, groove, and tab boundaries. "
                "Keep all rectangular tabs axis-aligned to the global X/Y directions and attached to the corresponding body side. "
                "Do not rotate tabs or other planar rectangular features by 45 degrees (or any oblique angle). "
                "Preserve the requested mounting tab count and hole layout."
            )
        repair_context = error.get("context")
        if repair_context is not None:
            system += (
                "\n\n## Repair Context\n"
                f"```json\n{self._format_repair_context(repair_context)}\n```"
            )
        elif plan is not None:
            system += (
                "\n\n## Repair Plan\n"
                f"```json\n{self._format_repair_context(plan)}\n```"
            )

        # Classify the failure → targeted hint + minimal-change directive (A1 + A3).
        fc = classify(
            error.get("type"), error.get("message", ""),
            error.get("traceback", ""), error.get("gate"),
        )
        hint = "" if drawing else f"\n\n具体修复建议: {fix_hint_for(fc)}"

        messages = [{"role": "user", "content": f"请修复上述代码错误。{hint}"}]

        t0 = time.time()
        logger.info(f"CodeGen.fix_error LLM call start (class={fc.key})")
        response = await self.client.chat.completions.create(
            model=settings.llm_model,
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.1,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.fix_error LLM call done in {time.time()-t0:.1f}s")

        text = self._complete_repair_text(response, "code repair")
        return self._extract_code(text)

    async def generate_step(
        self,
        step_description: str,
        accumulated_code: str,
        step_index: int,
        total_steps: int,
        plan_context: str = "",
    ) -> str:
        context_section = f"\n## 零件上下文\n{plan_context}\n" if plan_context else ""

        system = (
            "你正在分步构建 CAD 零件。当前已有以下代码:\n"
            f"```python\n{accumulated_code}\n```\n"
            f"{context_section}\n"
            "只生成当前步骤的新增代码，不重复 import 和已有代码。\n"
            "## 关键规则\n"
            "1. 代码片段末尾必须将 result 变量设为最终合并后的单一实体\n"
            "2. 新建的子特征（筋条、凸台、安装耳、减重槽等）必须用 result = result.union(feature) 或 result = result.cut(feature) 合并到主体\n"
            "3. 禁止创建独立的、未合并的实体。禁止调用 show_object()\n"
            "4. 如果需要在循环中创建阵列特征，每次循环都要 union/cut 到 result 上\n"
            "5. 保留用户指定的尺寸和特征，圆角失败时调整选边或构造顺序\n"
            "6. 尺寸单位为 mm，沿用已有坐标系，默认原点在零件底面中心，Z 轴向上\n\n"
            "只输出代码片段，不输出解释文字。"
        )

        messages = [
            {"role": "user", "content": f"步骤 {step_index + 1}/{total_steps}: {step_description}"}
        ]

        t0 = time.time()
        logger.info(f"CodeGen.generate_step LLM call start (step {step_index+1}/{total_steps})")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[{"role": "system", "content": system}] + messages,
        )
        logger.info(f"CodeGen.generate_step LLM call done in {time.time()-t0:.1f}s")

        text = response.choices[0].message.content
        return self._extract_code(text)

    async def generate_single_part(
        self,
        part_name: str,
        part_description: str,
        part_dimensions: dict,
        examples: list[dict],
        *, manufacturing_profile: ManufacturingProfile | None = None,
    ) -> str:
        """Generate code for a single part as a function make_{name}() -> cq.Workplane."""
        system = (
            "你是 CadQuery 编程专家。生成一个独立零件的完整代码。\n\n"
            "规则:\n"
            "1. 定义函数 make_{name}() 返回 cq.Workplane 对象\n"
            "2. 关键尺寸在函数外定义为变量\n"
            "3. 保留用户明确要求的几何特征与精度，不得擅自简化齿形、螺纹或省略结构\n"
            "4. 代码末尾: result = make_{name}()\n"
            "5. 最后一行: show_object(result)\n"
            "6. 只输出 Python 代码\n"
        ).format(name=part_name)
        system += (
            "\n连接拓扑约束：需要连接到主体的安装耳、凸台、筋或法兰必须与主体实体有实际体积重叠后再 union；"
            "不得使用正向间隙、仅面接触或仅线接触来连接。只有明确要求独立装配件时才保留分离实体。\n"
            "Each .workplane() must be based on a single co-planar face; do not use .faces(\"|Y\") or .faces(\"|X\") for opposite sides. "
            "不要调用 Workplane.cleanup()，该方法不是 CadQuery Workplane API。\n"
            "For rectangular enclosure assemblies, keep tabs and grooves axis-aligned to X/Y; do not rotate them by 45 degrees unless explicitly required.\n"
            "CadQuery subtraction rule: cutBlind() already returns the modified parent body when called on a workplane derived from "
            "parent.faces(...).workplane(); cutThruAll() and hole() follow the same rule. Always assign that return value directly. Never treat it as an independent cutter "
            "or subtract it from the same parent a second time. Build independent cutters from a fresh cq.Workplane when using parent.cut(cutter).\n"
        )

        if examples:
            system += self._format_examples(examples)

        user_content = (
            f"零件名称: {part_name}\n"
            f"零件描述: {part_description}\n"
            f"尺寸: {part_dimensions}\n"
        )
        if manufacturing_profile:
            user_content += '\n' + manufacturing_profile.prompt_context()

        t0 = time.time()
        logger.info(f"CodeGen.generate_single_part start: {part_name}")
        response = await self.client.chat.completions.create(
            stream=True,
            model=settings.llm_model,
            temperature=0.2,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
        )
        logger.info(f"CodeGen.generate_single_part done: {part_name} in {time.time()-t0:.1f}s")

        return self._extract_code(response.choices[0].message.content)

    async def generate_assembly_combiner(
        self,
        part_codes: list[dict],
    ) -> str:
        """Compose persisted part sources without rewriting them through an LLM.

        Every source runs in its own lexical scope.  This is required because
        independently generated parts routinely use the same parameter names
        (for example ``height``); concatenating them changes earlier functions'
        globals and therefore changes the already-validated component geometry.
        """
        if not part_codes:
            raise ValueError("assembly combine requires at least one part")

        component_blocks: list[str] = []
        add_lines: list[str] = []
        for index, part in enumerate(part_codes, 1):
            raw_source = str(part.get("code") or "").strip()
            if not raw_source:
                raise ValueError("assembly part source cannot be empty")
            clean_lines = [
                line
                for line in raw_source.splitlines()
                if not line.strip().startswith("show_object(")
                and not line.strip().startswith("from __future__ import ")
            ]
            clean_source = "\n".join(clean_lines).strip()
            if not clean_source:
                raise ValueError("assembly part source has no executable content")

            raw_position = part.get("position", [0, 0, 0])
            if not isinstance(raw_position, (list, tuple)) or len(raw_position) != 3:
                raise ValueError("assembly part position must contain three values")
            position = tuple(float(value) for value in raw_position)
            if any(not math.isfinite(value) for value in position):
                raise ValueError("assembly part position must be finite")

            component_name = f"_assembly_component_{index:02d}"
            component_blocks.append(
                f"def {component_name}():\n"
                f"{textwrap.indent(clean_source, '    ')}\n"
                "    return result"
            )
            child_name = str(part.get("name") or f"part_{index:02d}")
            color = str(part.get("color") or "lightgray")
            # The planner palette includes CSS silver, absent from OCCT's names.
            color_args = "192/255, 192/255, 192/255" if color.lower() == "silver" else repr(color)
            add_lines.append(
                "result.add("
                f"_assembly_anchor_to_origin({component_name}()), "
                f"name={child_name!r}, "
                f"loc=cq.Location({position!r}), color=cq.Color({color_args})"
                ")"
            )

        return (
            "import cadquery as cq\n\n"
            "def _assembly_anchor_to_origin(component):\n"
            "    bounds = component.val().BoundingBox()\n"
            "    # part_position targets the centre of the bottom bounding-box\n"
            "    # face.  Generated part sources may use different local origins,\n"
            "    # so normalise that documented anchor before assembly placement.\n"
            "    anchor = (\n"
            "        (bounds.xmin + bounds.xmax) / 2.0,\n"
            "        (bounds.ymin + bounds.ymax) / 2.0,\n"
            "        bounds.zmin,\n"
            "    )\n"
            "    return component.translate(tuple(-value for value in anchor))\n\n"
            + "\n\n".join(component_blocks)
            + "\n\nresult = cq.Assembly()\n"
            + "\n".join(add_lines)
            + "\n\nshow_object(result)\n"
        )

    async def fix_visual_issues(
        self, code: str, issues: list[str], suggestions: list[str],
        on_step=None, *, design_context: str = "",
    ) -> str:
        issues_text = "\n".join(f"- {i}" for i in issues)
        suggestions_text = "\n".join(f"- {s}" for s in suggestions)

        if on_step:
            from app.models.schemas import StepUpdate
            import asyncio
            result = on_step(StepUpdate(
                step="fixing_error", message="根据检查结果修复模型，并保留明确尺寸和已有特征。",
            ))
            if asyncio.iscoroutine(result):
                await result

        # The issues already contain the visual diagnosis. A separate prose-plan
        # completion can consume the reasoning budget before any code is produced.
        fix_system = (
            "你是 CadQuery 代码修复专家。请根据实际检查结果修复以下代码。\n\n"
            f"问题:\n{issues_text}\n\n建议:\n{suggestions_text}\n\n"
            f"当前代码:\n```python\n{code}\n```\n\n"
            "规则:\n"
            "- 建议仅供参考，保留用户明确要求、零件名称和装配位置，只修复有证据的问题。\n"
            "- 不得通过删除孔、筋、柱、耳、槽等必要特征来消除错误。\n"
            "- 装配体允许独立零件；仅在要求相连时合并，不擅自改变零件关系。\n"
            "- 只允许一次 show_object(result)。\n"
            "- 不得吞掉建模异常或用未完成的主体代替失败的特征。\n"
            "只输出修复后的完整 Python 代码，不输出分析、计划或解释。"
        )

        fix_response = await self.client.chat.completions.create(
            model=settings.llm_model,
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.1,
            messages=[
                {"role": "system", "content": fix_system},
                {"role": "user", "content": (design_context + "\n请根据检查结果修复代码。").strip()},
            ],
        )

        return self._extract_code(self._complete_repair_text(fix_response, "visual repair code"))

    def _extract_code(self, text: str) -> str:
        text = text.strip()
        if "```python" in text:
            start = text.index("```python") + len("```python")
            # Find closing ``` or use rest of text
            end_idx = text.find("```", start)
            if end_idx == -1:
                return text[start:].strip()
            return text[start:end_idx].strip()
        if "```" in text:
            start = text.index("```") + 3
            # Skip language identifier if on the same line
            newline_idx = text.find("\n", start)
            if newline_idx == -1:
                return text[start:].strip()
            start = newline_idx + 1
            end_idx = text.find("```", start)
            if end_idx == -1:
                return text[start:].strip()
            return text[start:end_idx].strip()
        return text.strip()

    def _close_truncated_code(self, code: str) -> str:
        """Attempt to close truncated code by balancing brackets and adding show_object."""
        # Count unclosed brackets
        opens = {"(": ")", "[": "]", "{": "}"}
        closes = {v: k for k, v in opens.items()}
        stack: list[str] = []
        in_string = False
        string_char = ""

        for ch in code:
            if in_string:
                if ch == string_char:
                    in_string = False
                continue
            if ch in ('"', "'"):
                in_string = True
                string_char = ch
            elif ch in opens:
                stack.append(opens[ch])
            elif ch in closes:
                if stack and stack[-1] == ch:
                    stack.pop()

        # Close unclosed brackets
        closing = "".join(reversed(stack))
        if closing:
            code = code.rstrip() + closing + "\n"

        # Ensure show_object(result) exists
        if "show_object" not in code:
            code += "\nshow_object(result)\n"

        return code

    def _format_examples(self, examples: list[dict]) -> str:
        if not examples:
            return ""
        parts = ["\n## 可复用 CAD 案例\n"]
        for index, example in enumerate(examples, 1):
            parts.append(f"### 案例 {index}: {example['description']}")
            if example.get("part_type") or example.get("category"):
                parts.append(f"- Type: {example.get('part_type') or example.get('category', '')}")
            if example.get("features_used"):
                parts.append(f"- Proven features: {', '.join(example['features_used'])}")
            if example.get("modeling_hints"):
                parts.append(f"- Modeling hints: {', '.join(example['modeling_hints'])}")
            if example.get("manufacturing_notes"):
                parts.append("- Manufacturing notes: " + "; ".join(example["manufacturing_notes"]))
            if example.get("failure_modes"):
                parts.append("- Common failure modes: " + "; ".join(example["failure_modes"]))
            if example.get("print_profile"):
                parts.append(f"- Print profile: {example['print_profile']}")
            parts.append(f"```python\n{example['code']}\n```\n")
        parts.append("将这些案例作为建模模式和 DFM 约束参考。只复用方法，不要照搬无关尺寸。")
        return "\n".join(parts)
